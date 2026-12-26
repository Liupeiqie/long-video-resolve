"""Run the current shared rough-Skill upload contract without copying fixtures."""
import importlib.util
from pathlib import Path

_source=Path(__file__).resolve().parents[2]/'long-video-resolve/scripts/test_heygen_upload.py'
_spec=importlib.util.spec_from_file_location('shared_upload_contract',_source)
_shared=importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_shared)
UploadTests=_shared.UploadTests
