import os
import re
import shutil
import cv2
import numpy as np
import fitz  # PyMuPDF
import pytesseract
from address_processor import AddressProcessor
from label_editor import LabelEditor

if shutil.which("tesseract"):
    pytesseract.pytesseract.tesseract_cmd = "tesseract"
elif os.path.exists(r"C:\Program Files\Tesseract-OCR\tesseract.exe"):
    pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

_UK_PC_RE = re.compile(r"\b([A-Z]{1,2}[0-9][A-Z0-9]?\s*[0-9][A-Z]{2})\b")


def _open_image(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        doc = fitz.open(path)
        try:
            page = doc[0]
            mat = fitz.Matrix(300 / 72, 300 / 72)
            pix = page.get_pixmap(matrix=mat, colorspace=fitz.csRGB)
            arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
            return cv2.cvtColor(arr, cv2.COLOR_RGB2BGR)
        finally:
            doc.close()
    img = cv2.imread(path)
    if img is None:
        raise RuntimeError(f"Cannot read image: {path}")
    return img


class EvriProcessor:
    @staticmethod
    def extract_postcode_ocr(image_path):
        """Extract the delivery UK postcode from an Evri label (image or PDF) using OCR."""
        try:
            img = _open_image(image_path)
            h, w = img.shape[:2]
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

            candidates = []
            for psm in (6, 11):
                data = pytesseract.image_to_data(
                    gray,
                    config=f"--oem 3 --psm {psm}",
                    output_type=pytesseract.Output.DICT,
                )
                lines = {}
                for i, raw_text in enumerate(data["text"]):
                    word = raw_text.strip()
                    if not word:
                        continue
                    key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
                    lines.setdefault(key, []).append((data["top"][i], word))

                for items in lines.values():
                    line_y = min(t for t, _ in items)
                    line_text = " ".join(word for _, word in items).upper()
                    is_return_line = any(kw in line_text for kw in ("RETURN", "SENDER", "FROM:"))
                    for match in _UK_PC_RE.findall(line_text):
                        if AddressProcessor.is_valid_uk_postcode(match):
                            formatted = AddressProcessor.format_uk_postcode(match)
                            candidates.append((is_return_line, line_y / max(1, h), formatted))

                if candidates:
                    break

            if not candidates:
                text = pytesseract.image_to_string(gray, config="--oem 3 --psm 6").upper()
                for match in _UK_PC_RE.findall(text):
                    if AddressProcessor.is_valid_uk_postcode(match):
                        return AddressProcessor.format_uk_postcode(match)
                return None

            # Prefer non-return lines; among those, prefer the main delivery zone (upper/mid label)
            non_return = [c for c in candidates if not c[0]]
            pool = non_return if non_return else candidates
            return pool[0][2]
        except Exception as e:
            print(f"⚠️ Evri OCR postcode extraction failed: {e}")
            return None

    @staticmethod
    def process_evri_label(image_path, warehouse, output_path):
        temp_img_path = None
        try:
            print("📦 Processing Evri Label...")
            if image_path.lower().endswith(".pdf"):
                img_array = _open_image(image_path)
                temp_img_path = output_path + "_temp.jpg"
                out_dir = os.path.dirname(temp_img_path)
                if out_dir:
                    os.makedirs(out_dir, exist_ok=True)
                cv2.imwrite(temp_img_path, img_array)
                source_path = temp_img_path
            else:
                source_path = image_path

            result = LabelEditor.replace_address_on_label(source_path, warehouse, output_path)
            if result and os.path.exists(output_path):
                return {
                    "output_path": output_path,
                    "tracking": "N/A",
                    "barcode_type": "N/A",
                    "delivery_postcode": warehouse.get("postcode", "N/A"),
                }
            return None
        except Exception as e:
            print(f"❌ Error in Evri Processor: {e}")
            return None
        finally:
            if temp_img_path and os.path.exists(temp_img_path):
                try:
                    os.remove(temp_img_path)
                except OSError:
                    pass
