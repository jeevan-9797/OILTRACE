# Implemented stack

- Persistence: Supabase services exposing PostgreSQL/PostGIS. The backend imports the Supabase client and queries PostgREST; there is no separate self-hosted PostgreSQL service in this checkout.
- Vision: Ultralytics YOLO segmentation with PyTorch on CPU.
- Frontend: React and Leaflet-style map rendering.
- Environmental inputs: the backend reads the Supabase `weather_ocean_data` table. The deployed provider name is TODO(source used by code) until the data source metadata is confirmed.
- CPU runtime wording: ONNX Runtime is the intended CPU optimization path. No GPU/TensorRT path is present in the checked-in implementation.

