# Dataset audit

The repository contains DARTIS Sentinel-1 SAR imagery preparation scripts and YOLO segmentation configuration. The checked-in YAML files declare `images/train` and `images/val`; they do not declare a test split. The label format is YOLO segmentation format as used by `bbox_to_seg.py` and `prepare_yolo_dataset.py`.

The repository does not contain a verified clean held-out test manifest. Do not report mAP@50 or mask IoU until a clean split is created and evaluated by `scripts/eval_segmentation.py`.

The DARTIS dataset README/page was not included in this repository, so this document does not expand the DARTIS acronym.

