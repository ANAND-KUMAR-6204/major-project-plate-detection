
import os
import cv2
import numpy as np

# YOLOv8 integration (uses ultralytics package)
# Note: ultralytics must be installed in the user's environment:
# pip install ultralytics
try:
    from ultralytics import YOLO
    _HAS_ULTRALYTICS = True
except Exception:
    _HAS_ULTRALYTICS = False

class YOLODetector:
    def __init__(self, weights_path='models/yolov8n-license-plate.pt', device='cpu', conf=0.25, iou=0.5):
        if not _HAS_ULTRALYTICS:
            raise ImportError('ultralytics YOLO is not installed. pip install ultralytics')
        
        # Create models directory if it doesn't exist
        os.makedirs(os.path.dirname(weights_path) if os.path.dirname(weights_path) else 'models', exist_ok=True)
        
        # Check if weights exist, if not, download a general model
        if not os.path.exists(weights_path):
            print(f"Weights not found at: {weights_path}. Downloading YOLOv8n model...")
            try:
                # Always use a general YOLOv8 model since we don't have a specific license plate model
                general_weights = 'models/yolov8n.pt'
                if not os.path.exists(general_weights):
                    print(f"Downloading general YOLOv8n model...")
                    # This will download the model from the ultralytics servers
                    self.model = YOLO('yolov8n.pt')
                    # Save the model to the specified path
                    self.model.save(general_weights)
                    print(f"Model downloaded and saved to: {general_weights}")
                weights_path = general_weights
                print(f"Using general YOLOv8n model: {weights_path}")
            except Exception as e:
                print(f"Error downloading model: {e}")
                raise FileNotFoundError(f"Could not download weights. Error: {e}")
        
        self.model = YOLO(weights_path)
        self.conf = conf
        self.iou = iou
        self.weights_path = weights_path
        
        # Set up class names and vehicle class IDs for detection
        try:
            self.names = self.model.model.names  # type: ignore[attr-defined]
            
            # For general YOLOv8 model, use vehicle classes (car, truck, bus, motorcycle)
            vehicle_classes = ['car', 'truck', 'bus', 'motorcycle']
            self.vehicle_class_ids = {i for i, n in self.names.items() if str(n).lower() in vehicle_classes}
            
            # Try to find license plate class IDs if available
            self.plate_class_ids = {i for i, n in self.names.items() if 'plate' in str(n).lower() or 'license' in str(n).lower()}
            
            # If no specific plate classes found, use vehicle classes as fallback
            if not self.plate_class_ids:
                self.plate_class_ids = self.vehicle_class_ids
                print(f"Using vehicle classes for detection: {[self.names[i] for i in self.plate_class_ids if i in self.names]}")
            
            print(f"Model loaded successfully: {weights_path}")
            print(f"Detection classes: {[self.names[i] for i in self.plate_class_ids if i in self.names]}")
        except Exception as e:
            print(f"Error setting up class names: {e}")
            self.names = None
            self.plate_class_ids = set()
            self.vehicle_class_ids = set()

    def detect(self, image):
        """Run YOLO inference on an image (numpy BGR image).
        Returns a list of detections: [{'xyxy':(x1,y1,x2,y2), 'conf':float, 'cls':int}, ...]
        """
        # ultralytics accepts either file path or ndarray in RGB
        img_rgb = cv2.cvtColor(image, cv2.COLOR_BGR2RGB)
        
        # Run inference with higher resolution for better small object detection
        results = self.model.predict(
            source=img_rgb, 
            conf=self.conf, 
            iou=self.iou, 
            verbose=False,
            imgsz=640  # Use higher resolution for better detection of small plates
        )
        
        detections = []
        if len(results) == 0:
            return detections
            
        res = results[0]
        
        # Process detections
        try:
            boxes = res.boxes.xyxy.cpu().numpy()  # shape (n,4)
            scores = res.boxes.conf.cpu().numpy()
            classes = res.boxes.cls.cpu().numpy().astype(int)
            
            # For debugging
            print(f"Found {len(boxes)} objects in the image")
            
            # If we're using a general model, we need to look for vehicles first
            is_general_model = 'yolov8n.pt' in self.weights_path
            
            # If using general model, first detect vehicles, then extract potential plate regions
            if is_general_model and self.vehicle_class_ids:
                print(f"Using general model to detect vehicles")
                
                # First pass: detect vehicles
                vehicle_detections = []
                for b, s, c in zip(boxes, scores, classes):
                    if int(c) in self.vehicle_class_ids:
                        x1, y1, x2, y2 = map(int, b.tolist())
                        vehicle_detections.append({
                            'xyxy': (x1, y1, x2, y2),
                            'conf': float(s),
                            'cls': int(c),
                            'name': self.names[int(c)] if self.names and int(c) in self.names else 'unknown'
                        })
                
                print(f"Found {len(vehicle_detections)} vehicles")
                
                # If we found vehicles, extract potential plate regions from lower part of vehicles
                if vehicle_detections:
                    for veh in vehicle_detections:
                        x1, y1, x2, y2 = veh['xyxy']
                        # Focus on the lower half of the vehicle where plates are typically located
                        plate_y1 = y1 + (y2 - y1) // 2  # Start from middle of vehicle
                        plate_height = (y2 - plate_y1) // 2  # Use half of the lower portion
                        
                        # Add this region as a potential plate
                        detections.append({
                            'xyxy': (x1, plate_y1, x2, plate_y1 + plate_height),
                            'conf': veh['conf'] * 0.9,  # Slightly lower confidence for derived regions
                            'cls': -1,  # Special class for derived plate regions
                            'name': 'derived_plate_region'
                        })
            
            # Process all detections (or add direct plate detections if we have plate classes)
            for b, s, c in zip(boxes, scores, classes):
                # If we have plate classes defined, filter by them
                if self.plate_class_ids and int(c) not in self.plate_class_ids:
                    continue
                    
                x1, y1, x2, y2 = map(int, b.tolist())
                
                # Calculate aspect ratio to filter out non-plate-like shapes
                width, height = x2 - x1, y2 - y1
                aspect_ratio = width / height if height > 0 else 0
                
                # License plates typically have aspect ratios between 2:1 and 5:1
                # For general model, be more lenient with aspect ratio filtering
                min_ratio = 1.5 if is_general_model else 2.0
                max_ratio = 6.0 if is_general_model else 5.0
                
                # Skip detections with inappropriate aspect ratios
                if aspect_ratio < min_ratio or aspect_ratio > max_ratio:
                    continue
                
                detections.append({
                    'xyxy': (x1, y1, x2, y2),
                    'conf': float(s),
                    'cls': int(c),
                    'name': self.names[int(c)] if self.names and int(c) in self.names else 'unknown'
                })
            
            # Sort detections by confidence (highest first)
            detections = sorted(detections, key=lambda x: x['conf'], reverse=True)
            
        except Exception as e:
            print(f"Error processing YOLO detections: {e}")
            # Try to handle older ultralytics versions
            try:
                # Older ultralytics versions might have different result structure
                for det in res.xyxy[0]:
                    x1, y1, x2, y2, conf, cls = det.tolist()
                    x1, y1, x2, y2, cls = map(int, [x1, y1, x2, y2, cls])
                    
                    # Skip if not a plate class (if we have plate classes defined)
                    if self.plate_class_ids and cls not in self.plate_class_ids:
                        continue
                        
                    # Calculate aspect ratio for filtering
                    width, height = x2 - x1, y2 - y1
                    aspect_ratio = width / height if height > 0 else 0
                    
                    # Skip detections with inappropriate aspect ratios
                    if aspect_ratio < 1.5 or aspect_ratio > 6.0:
                        continue
                        
                    detections.append({
                        'xyxy': (x1, y1, x2, y2),
                        'conf': float(conf),
                        'cls': cls
                    })
                    
                # Sort by confidence
                detections = sorted(detections, key=lambda x: x['conf'], reverse=True)
            except Exception as e2:
                print(f"Failed to process results with fallback method: {e2}")
                
        return detections
