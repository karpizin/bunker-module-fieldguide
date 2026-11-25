"""Install hash-pinned OCR data and its license during the image build."""

import hashlib
import time
import urllib.request
from pathlib import Path


REVISION = "87416418657359cb625c412a48b6e1d6d41c29bd"
BASE_URL = f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/{REVISION}"
DESTINATION = Path("/usr/share/tessdata")
FILES = {
    "eng.traineddata": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    "rus.traineddata": "e16e5e036cce1d9ec2b00063cf8b54472625b9e14d893a169e2b0dedeb4df225",
    "LICENSE": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
}


def download_verified(name: str, expected_hash: str) -> None:
    last_error = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"{BASE_URL}/{name}", timeout=45) as response:
                data = response.read(16 * 1024 * 1024 + 1)
            if len(data) > 16 * 1024 * 1024:
                raise ValueError(f"{name} exceeds download limit")
            actual_hash = hashlib.sha256(data).hexdigest()
            if actual_hash != expected_hash:
                raise ValueError(f"{name} SHA-256 mismatch: {actual_hash}")
            (DESTINATION / name).write_bytes(data)
            return
        except (OSError, ValueError) as error:
            last_error = error
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Could not install verified {name}") from last_error


DESTINATION.mkdir(parents=True, exist_ok=True)
for filename, sha256 in FILES.items():
    download_verified(filename, sha256)
