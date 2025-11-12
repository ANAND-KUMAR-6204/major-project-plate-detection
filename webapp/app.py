
from flask import Flask, render_template, request, redirect, url_for, send_from_directory, jsonify, abort
import sqlite3, os, time, uuid, cv2, datetime
from pathlib import Path
from werkzeug.utils import secure_filename
import sys

# Add the src directory to path for imports
src_path = Path(__file__).resolve().parent.parent / 'src'
sys.path.insert(0, str(src_path))

from enhanced_plate_detection import detect_plate_enhanced, crop_plate
from plate_detection import detect_plate_contour  # Keep for fallback
from enhanced_ocr import read_plate_with_confidence, EnhancedOCR
from ocr_recognition import OCRReader
from database import init_db, insert_plate
from smart_parking import SmartParkingSystem, VIOLATION_TYPES, VEHICLE_TYPES
from robust_plate_pipeline import RobustPlatePipeline

try:
    from yolo_detector import YOLODetector
    _HAS_YOLO = True
except Exception:
    _HAS_YOLO = False

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024  # 16MB max file size
app.config['UPLOAD_FOLDER'] = 'uploads'
app.secret_key = 'your-secret-key-here'

# Initialize Smart Parking System
parking_system = SmartParkingSystem()

# Ensure upload directory exists
upload_dir = Path(__file__).resolve().parent / 'uploads'
upload_dir.mkdir(exist_ok=True)

DB = Path(__file__).resolve().parents[1] / 'results' / 'plates.db'
CHALLAN_DIR = Path(__file__).resolve().parents[1] / 'results' / 'challans'
CHALLAN_DIR.mkdir(parents=True, exist_ok=True)
results_dir = Path(__file__).resolve().parents[1] / 'results' / 'detected_images'
results_dir.mkdir(parents=True, exist_ok=True)
# Debug directory to store attempted crops even on failure
DEBUG_SAVE = True
debug_dir = Path(__file__).resolve().parents[1] / 'results' / 'debug'
debug_dir.mkdir(parents=True, exist_ok=True)

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'bmp'}

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def detect_plate_from_image(image_path, detector='yolo', weights=None, ocr_backend='easyocr'):
    """Detect plate from uploaded image and return plate text and processed image path"""
    try:
        image = cv2.imread(str(image_path))
        if image is None:
            return None, None, "Failed to read image"
        # Safety: downscale very large uploads to speed up processing
        try:
            h, w = image.shape[:2]
            max_dim = 1600
            if max(h, w) > max_dim:
                scale = max_dim / float(max(h, w))
                image = cv2.resize(image, (int(w * scale), int(h * scale)), interpolation=cv2.INTER_AREA)
        except Exception:
            pass

        # 1) Try YOLO license-plate model
        plate_img = None
        detection_method_used = None
        yolo_weights = weights or str((Path(__file__).resolve().parents[1] / 'models' / 'yolov8n.pt'))
        
        # We'll let the YOLODetector handle downloading the general model if needed
        print(f"Using weights path: {yolo_weights} (YOLODetector will download if needed)")
        print(f"Detector selected: {detector}, OCR backend: {ocr_backend}")
        
        if _HAS_YOLO and detector == 'yolo':
            try:
                print(f"Initializing YOLOv8 detector with weights: {yolo_weights}")
                yd = YOLODetector(weights_path=yolo_weights, conf=0.25, iou=0.45)
                dets = yd.detect(image)
                
                if dets:
                    print(f"Found {len(dets)} potential detections")
                    
                    # Save all detections for debugging
                    debug_img = image.copy()
                    for i, det in enumerate(dets):
                        x1, y1, x2, y2 = det['xyxy']
                        cv2.rectangle(debug_img, (x1, y1), (x2, y2), (0, 255, 0), 2)
                        label = f"{det.get('name', 'obj')} {det['conf']:.2f}"
                        cv2.putText(debug_img, label, (x1, y1-10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (0, 255, 0), 2)
                    
                    os.makedirs(str(Path(__file__).resolve().parents[1] / 'results' / 'debug'), exist_ok=True)
                    debug_path = os.path.join(str(Path(__file__).resolve().parents[1] / 'results' / 'debug'), 
                                             os.path.basename(str(image_path)))
                    cv2.imwrite(debug_path, debug_img)
                    
                    # Process the best detection
                    best = max(dets, key=lambda d: d['conf'])
                    x1, y1, x2, y2 = best['xyxy']
                    
                    # Add padding around the detection
                    ph, pw = image.shape[:2]
                    pad = int(0.15 * max(ph, pw))  # Increased padding slightly
                    x1 = max(0, x1 - pad); y1 = max(0, y1 - pad)
                    x2 = min(pw - 1, x2 + pad); y2 = min(ph - 1, y2 + pad)
                    
                    plate_img = image[y1:y2, x1:x2]
                    
                    # Apply preprocessing to enhance plate image
                    try:
                        # Resize for better OCR if too small
                        min_width = 150
                        if plate_img.shape[1] < min_width:
                            scale = min_width / plate_img.shape[1]
                            plate_img = cv2.resize(plate_img, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
                        
                        # Optional: enhance contrast for better OCR
                        gray_plate = cv2.cvtColor(plate_img, cv2.COLOR_BGR2GRAY)
                        gray_plate = cv2.equalizeHist(gray_plate)
                        
                        # Keep both original and enhanced versions
                        detection_method_used = 'yolo_enhanced'
                    except Exception as e:
                        print(f"Error enhancing plate image: {e}")
                        detection_method_used = 'yolo'
                else:
                    print("No detections found with YOLOv8")
            except Exception as e:
                print(f"YOLO detection failed: {e}")

        # 2) If YOLO missing/failed or not selected, use robust contour-based pipeline
        text = ''
        confidence = 0.0
        if plate_img is None and detector == 'robust':
            try:
                pipeline = RobustPlatePipeline(languages=['en'])
                text, box, plate2, confidence, info = pipeline.process_image(image)
                if box is not None and plate2 is not None:
                    plate_img = plate2
                    detection_method_used = f"robust:{info.get('detection_method','enhanced')}"
            except Exception as e:
                print(f"Robust pipeline failed: {e}")

        # 3) Enhanced/contour methods
        if plate_img is None and detector in ['enhanced', 'contour']:
            if detector == 'enhanced':
                try:
                    box = detect_plate_enhanced(image)
                    if box is not None:
                        plate_img = crop_plate(image, box)
                        detection_method_used = 'enhanced'
                except Exception:
                    pass
            elif detector == 'contour':
                try:
                    box = detect_plate_contour(image)
                    if box is not None:
                        plate_img = crop_plate(image, box)
                        detection_method_used = 'contour'
                except Exception:
                    pass
        
        # 4) As last resort if still no detection, try fallback methods
        if plate_img is None:
            # Try robust pipeline first
            try:
                pipeline = RobustPlatePipeline(languages=['en'])
                text, box, plate2, confidence, info = pipeline.process_image(image)
                if box is not None and plate2 is not None:
                    plate_img = plate2
                    detection_method_used = f"robust_fallback:{info.get('detection_method','enhanced')}"
            except Exception as e:
                print(f"Robust pipeline fallback failed: {e}")
            
            # Then try enhanced
            if plate_img is None:
                try:
                    box = detect_plate_enhanced(image)
                    if box is not None:
                        plate_img = crop_plate(image, box)
                        detection_method_used = 'enhanced_fallback'
                except Exception:
                    pass
            
            # Finally try basic contour
            if plate_img is None:
                try:
                    box = detect_plate_contour(image)
                    if box is not None:
                        plate_img = crop_plate(image, box)
                        detection_method_used = 'contour_fallback'
                except Exception:
                    pass
        if plate_img is None:
            return None, None, 'No plate detected in image'

        # OCR (use existing text/confidence if provided by robust)
        ocr_method_used = ocr_backend
        if not text:
            # Use the OCR backend selected by user
            if ocr_backend == 'enhanced':
                try:
                    text, confidence = read_plate_with_confidence(plate_img)
                    ocr_method_used = 'enhanced'
                except Exception as e:
                    print(f"Enhanced OCR failed: {e}")
                    # Fallback to basic EasyOCR
                    try:
                        reader = OCRReader(backend='easyocr')
                        text = reader.read_plate(plate_img)
                        confidence = 70.0
                        ocr_method_used = 'easyocr_fallback'
                    except Exception:
                        text, confidence = '', 0.0
            else:
                # Use basic OCR backend directly (easyocr or tesseract)
                try:
                    reader = OCRReader(backend=ocr_backend)
                    text = reader.read_plate(plate_img)
                    confidence = 70.0
                    ocr_method_used = ocr_backend
                except Exception as e:
                    print(f"{ocr_backend} OCR failed: {e}")
                    text, confidence = '', 0.0

        cleaned = (text or '').strip().upper().replace(' ', '')
        if not cleaned or len(cleaned) < 5:
            # Save debug crop
            try:
                dbg_path = debug_dir / f"poor_quality_{int(time.time())}_{os.path.basename(image_path)}"
                cv2.imwrite(str(dbg_path), plate_img)
            except Exception:
                pass
            return None, None, f"Poor quality text detected: '{text}' (confidence: {confidence:.1f}%)"
        text = cleaned

        # Save cropped plate image
        filename = f"detected_{int(time.time())}_{os.path.basename(image_path)}"
        out_path = results_dir / filename
        cv2.imwrite(str(out_path), plate_img)

        # Save to DB
        init_db()
        insert_plate(text, datetime.datetime.now().isoformat(), speed=None, image_path=str(out_path))

        success_message = {
            'text': text,
            'confidence': confidence,
            'detection_method': detection_method_used or 'unknown',
            'ocr_method': ocr_method_used
        }
        return text, str(out_path), None, success_message
    except Exception as e:
        return None, None, f"Error processing image: {str(e)}"

def query_db(limit=100):
    if not DB.exists():
        return []
    conn = sqlite3.connect(str(DB))
    cur = conn.cursor()
    cur.execute('SELECT id, plate, timestamp, speed, image_path FROM plates ORDER BY id DESC LIMIT ?', (limit,))
    rows = cur.fetchall()
    conn.close()
    return rows

@app.route('/', methods=['GET', 'POST'])
def index():
    if request.method == 'POST':
        if 'file' not in request.files:
            return render_template('upload.html', error='No file selected')
        
        file = request.files['file']
        if file.filename == '':
            return render_template('upload.html', error='No file selected')
        
        if file and allowed_file(file.filename):
            filename = secure_filename(file.filename)
            timestamp = str(int(time.time()))
            filename = f"{timestamp}_{filename}"
            filepath = upload_dir / filename
            file.save(str(filepath))
            
            # Detect plate
            detector = request.form.get('detector', 'yolo')
            ocr_backend = request.form.get('ocr', 'easyocr')
            result = detect_plate_from_image(
                filepath, detector=detector, ocr_backend=ocr_backend
            )
            
            # Handle different return formats
            if len(result) == 4:
                plate_text, processed_image, error, success_info = result
            else:
                plate_text, processed_image, error = result
                success_info = None
            
            if error:
                return render_template('upload.html', error=error, uploaded_image=f'/uploads/{filename}')
            elif plate_text:
                # Create enhanced success message
                if success_info:
                    confidence = success_info.get('confidence', 0)
                    detection_method = success_info.get('detection_method', 'unknown')
                    ocr_method = success_info.get('ocr_method', 'unknown')
                    success_msg = f'Plate detected: {plate_text} (Confidence: {confidence:.1f}%, Detection: {detection_method}, OCR: {ocr_method})'
                else:
                    success_msg = f'Plate detected: {plate_text}'
                    
                return render_template('upload.html', 
                                       success=success_msg,
                                       uploaded_image=f'/uploads/{filename}',
                                       processed_image=f'/static-results/{os.path.basename(processed_image)}',
                                       plate_text=plate_text,
                                       detection_info=success_info)
            else:
                return render_template('upload.html', 
                                       error='No plate detected in the image',
                                       uploaded_image=f'/uploads/{filename}')
        else:
            return render_template('upload.html', error='Invalid file type. Please upload an image file.')
    
    return render_template('upload.html')

@app.route('/upload', methods=['GET', 'POST'])
def upload_file():
    return redirect(url_for('index'))

@app.route('/dashboard')
def dashboard():
    rows = query_db(100)
    return render_template('dashboard.html', rows=rows)

@app.route('/api/plates', methods=['GET'])
def api_plates():
    rows = query_db(500)
    data = []
    for r in rows:
        data.append({'id': r[0], 'plate': r[1], 'timestamp': r[2], 'speed': r[3], 'image': (r[4].split('/')[-1] if r[4] else None)})
    return jsonify(data)

@app.route('/challan/create', methods=['POST'])
def create_challan():
    # Expected form data: plate, fine_amount (optional), reason (optional)
    plate = request.form.get('plate')
    fine = request.form.get('fine', '0')
    reason = request.form.get('reason', 'Traffic violation')
    if not plate:
        return jsonify({'error': 'plate required'}), 400
    # create a simple challan id and HTML file
    challan_id = str(uuid.uuid4())[:8]
    timestamp = time.strftime('%Y-%m-%d %H:%M:%S')
    challan_html = render_template('challan.html', challan_id=challan_id, plate=plate, fine=fine, reason=reason, timestamp=timestamp)
    path = CHALLAN_DIR / f'challan_{challan_id}.html'
    with open(path, 'w', encoding='utf-8') as f:
        f.write(challan_html)
    return jsonify({'challan_id': challan_id, 'url': f'/challan/{challan_id}'}), 201

@app.route('/challan/<challan_id>')
def view_challan(challan_id):
    path = CHALLAN_DIR / f'challan_{challan_id}.html'
    if not path.exists():
        abort(404)
    return send_from_directory(str(CHALLAN_DIR), path.name)

@app.route('/static-results/<path:filename>')
def static_results(filename):
    results_path = Path(__file__).resolve().parents[1] / 'results' / 'detected_images'
    return send_from_directory(str(results_path), filename)

@app.route('/uploads/<filename>')
def uploaded_file(filename):
    return send_from_directory(str(upload_dir), filename)

# simple route to stream an output video (served as static file for now)
@app.route('/video/<path:filename>')
def stream_video(filename):
    video_path = Path('results') / filename
    if not video_path.exists():
        abort(404)
    return send_from_directory('results', filename)

def get_fresh_parking_data():
    """Helper function to get fresh parking status and active sessions"""
    parking_status = parking_system.get_parking_status()
    
    # Calculate total spots and available spots
    total_spots = sum(zone[1] for zone in parking_status['zones'])
    available_spots = total_spots - parking_status['active_sessions']
    parking_status['total_spots'] = total_spots
    parking_status['available_spots'] = available_spots
    
    # Get active parking sessions (compute duration in Python to avoid timezone issues)
    import sqlite3
    conn = sqlite3.connect(str(PARKING_DB_PATH))
    cursor = conn.cursor()
    cursor.execute('''
        SELECT ps.session_id, ps.plate_number, ps.entry_time, ps.vehicle_type,
               ps.vehicle_type, pz.zone_name, psp.spot_number
        FROM parking_sessions ps
        JOIN parking_zones pz ON ps.zone_id = pz.id
        LEFT JOIN parking_spots psp ON ps.spot_id = psp.id
        WHERE ps.is_active = 1
        ORDER BY ps.entry_time DESC
    ''')
    rows = cursor.fetchall()
    conn.close()

    # Build tuples compatible with the template: add computed duration as last element
    active_sessions = []
    for r in rows:
        # r: (session_id, plate_number, entry_time, vehicle_type, vehicle_type_dup, zone_name, spot_number)
        try:
            duration = parking_system.calculate_session_duration(r[2])
        except Exception:
            duration = 'Active'
        active_sessions.append((r[0], r[1], r[2], r[3], r[4], r[5], r[6], duration))
    
    return parking_status, active_sessions

@app.route('/parking', methods=['GET'])
def parking_dashboard():
    """Smart parking management dashboard"""
    parking_status, active_sessions = get_fresh_parking_data()
    
    return render_template('parking_dashboard.html', 
                         parking_status=parking_status,
                         active_sessions=active_sessions)

@app.route('/parking/entry', methods=['POST'])
def parking_entry():
    """Handle vehicle entry to parking with automatic plate detection"""
    zone_name = request.form.get('zone_name')
    vehicle_type = request.form.get('vehicle_type', 'CAR')
    detector = request.form.get('detector', 'robust')
    
    # Get parking status for rendering
    parking_status, active_sessions = get_fresh_parking_data()
    
    # Check if image was uploaded
    if 'image' not in request.files or not request.files['image'].filename:
        return render_template('parking_dashboard.html', 
                             parking_status=parking_status,
                             active_sessions=active_sessions,
                             result_message='Please upload an image for plate detection',
                             result_success=False)
    
    file = request.files['image']
    if not allowed_file(file.filename):
        return render_template('parking_dashboard.html', 
                             parking_status=parking_status,
                             active_sessions=active_sessions,
                             result_message='Invalid file type. Please upload an image.',
                             result_success=False)
    
    # Save uploaded image
    filename = secure_filename(file.filename)
    timestamp = str(int(time.time()))
    filename = f"entry_{timestamp}_{filename}"
    filepath = upload_dir / filename
    file.save(str(filepath))
    image_path = str(filepath)
    
    # Auto-detect plate from image
    print(f"Detecting plate from entry image using {detector} detector...")
    result = detect_plate_from_image(filepath, detector=detector, ocr_backend='enhanced')
    
    # Handle detection results
    if len(result) == 4:
        plate_text, processed_image, error, success_info = result
    else:
        plate_text, processed_image, error = result
        success_info = None
    
    if error or not plate_text:
        # Get fresh data for error response too
        parking_status, active_sessions = get_fresh_parking_data()
        return render_template('parking_dashboard.html', 
                             parking_status=parking_status,
                             active_sessions=active_sessions,
                             result_message=f'Plate detection failed: {error or "No plate detected"}',
                             result_success=False)
    
    # Process entry with detected plate
    print(f"Detected plate: {plate_text}")
    success, message = parking_system.vehicle_entry(plate_text, zone_name, vehicle_type, image_path)
    
    # Add detection info to message
    if success and success_info:
        confidence = success_info.get('confidence', 0)
        detection_method = success_info.get('detection_method', 'unknown')
        message = f"{message}\n🔍 Detected: {plate_text} (Confidence: {confidence:.1f}%, Method: {detection_method})"
    
    # Get fresh data AFTER entry operation to show updated UI
    parking_status, active_sessions = get_fresh_parking_data()
    
    return render_template('parking_dashboard.html', 
                         parking_status=parking_status,
                         active_sessions=active_sessions,
                         result_message=message,
                         result_success=success)

@app.route('/parking/exit', methods=['POST'])
def parking_exit():
    """Handle vehicle exit from parking with automatic plate detection"""
    detector = request.form.get('detector', 'robust')
    
    # Get parking status for rendering
    parking_status, active_sessions = get_fresh_parking_data()
    
    # Check if image was uploaded
    if 'image' not in request.files or not request.files['image'].filename:
        return render_template('parking_dashboard.html', 
                             parking_status=parking_status,
                             active_sessions=active_sessions,
                             result_message='Please upload an image for plate detection',
                             result_success=False)
    
    file = request.files['image']
    if not allowed_file(file.filename):
        return render_template('parking_dashboard.html', 
                             parking_status=parking_status,
                             active_sessions=active_sessions,
                             result_message='Invalid file type. Please upload an image.',
                             result_success=False)
    
    # Save uploaded image
    filename = secure_filename(file.filename)
    timestamp = str(int(time.time()))
    filename = f"exit_{timestamp}_{filename}"
    filepath = upload_dir / filename
    file.save(str(filepath))
    image_path = str(filepath)
    
    # Auto-detect plate from image
    print(f"Detecting plate from exit image using {detector} detector...")
    result = detect_plate_from_image(filepath, detector=detector, ocr_backend='enhanced')
    
    # Handle detection results
    if len(result) == 4:
        plate_text, processed_image, error, success_info = result
    else:
        plate_text, processed_image, error = result
        success_info = None
    
    if error or not plate_text:
        # Get fresh data for error response too
        parking_status, active_sessions = get_fresh_parking_data()
        return render_template('parking_dashboard.html', 
                             parking_status=parking_status,
                             active_sessions=active_sessions,
                             result_message=f'Plate detection failed: {error or "No plate detected"}',
                             result_success=False)
    
    # Process exit with detected plate
    print(f"Detected plate: {plate_text}")
    success, exit_result = parking_system.vehicle_exit(plate_text, image_path)
    
    # Prepare message and details
    message = exit_result if isinstance(exit_result, str) else exit_result.get('message', 'Exit processed')
    parking_details = exit_result if isinstance(exit_result, dict) else None
    
    # Add detection info to message
    if success and success_info:
        confidence = success_info.get('confidence', 0)
        detection_method = success_info.get('detection_method', 'unknown')
        message = f"{message}\n🔍 Detected: {plate_text} (Confidence: {confidence:.1f}%, Method: {detection_method})"
    
    # Get fresh data AFTER exit operation to show updated UI
    parking_status, active_sessions = get_fresh_parking_data()
    
    return render_template('parking_dashboard.html', 
                         parking_status=parking_status,
                         active_sessions=active_sessions,
                         result_message=message,
                         result_success=success,
                         parking_details=parking_details)

@app.route('/parking/register', methods=['POST'])
def parking_register():
    """Register a vehicle for parking passes"""
    plate_number = request.form.get('plate_number')
    owner_name = request.form.get('owner_name')
    owner_phone = request.form.get('owner_phone')
    owner_email = request.form.get('owner_email')
    vehicle_type = request.form.get('vehicle_type', 'CAR')
    pass_type = request.form.get('pass_type', 'MONTHLY')
    
    # Set pass duration based on type
    pass_duration = {
        'DAILY': 1,
        'MONTHLY': 30,
        'VIP': 365
    }.get(pass_type, 30)
    
    success, message = parking_system.register_vehicle(
        plate_number, owner_name, owner_phone, owner_email, 
        vehicle_type, pass_type, pass_duration
    )
    
    # Get fresh data AFTER registration
    parking_status, active_sessions = get_fresh_parking_data()
    
    return render_template('parking_dashboard.html', 
                         parking_status=parking_status,
                         active_sessions=active_sessions,
                         result_message=message,
                         result_success=success)

@app.route('/api/parking/status')
def api_parking_status():
    """API endpoint for parking status"""
    return jsonify(parking_system.get_parking_status())

@app.route('/api/parking/history/<plate_number>')
def api_parking_history(plate_number):
    """API endpoint for vehicle parking history"""
    history = parking_system.get_vehicle_parking_history(plate_number)
    return jsonify({
        'plate_number': plate_number,
        'history': history
    })

from smart_parking import PARKING_DB_PATH

if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0')
