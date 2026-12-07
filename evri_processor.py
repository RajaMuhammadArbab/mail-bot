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
_LABEL_HINT_WORDS = ("EVRI", "DESTINATION", "C2B", "ZONE", "WEIGHT IN KG", "REFERENCE 1")
_ROTATIONS = (
    (0, None, None),
    (90, cv2.ROTATE_90_CLOCKWISE, cv2.ROTATE_90_COUNTERCLOCKWISE),
    (270, cv2.ROTATE_90_COUNTERCLOCKWISE, cv2.ROTATE_90_CLOCKWISE),
    (180, cv2.ROTATE_180, cv2.ROTATE_180),
)


def _rotate_img(img, cv_code):
    return cv2.rotate(img, cv_code) if cv_code is not None else img


def _render_pdf_pages(pdf_path, zoom=4.0):
    doc = fitz.open(pdf_path)
    pages = []
    try:
        mat = fitz.Matrix(zoom, zoom)
        for page in doc:
            pix = page.get_pixmap(matrix=mat, colorspace=fitz.csRGB)
            arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
            pages.append(cv2.cvtColor(arr, cv2.COLOR_RGB2BGR))
    finally:
        doc.close()
    return pages


def _extract_postcodes_from_img(img):
    """Return list of (is_return_line, is_label_page, formatted_postcode) from upright image."""
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    h, w = gray.shape
    if w < 900:
        scale = 2
        gray_ocr = cv2.resize(gray, (w * scale, h * scale), interpolation=cv2.INTER_CUBIC)
    else:
        scale = 1
        gray_ocr = gray

    found = []
    seen_pcs = set()
    full_text_upper = ""

    for psm in (11, 6):
        data = pytesseract.image_to_data(
            gray_ocr,
            config=f"--oem 3 --psm {psm}",
            output_type=pytesseract.Output.DICT,
        )
        lines = {}
        for i, raw_text in enumerate(data["text"]):
            word = raw_text.strip()
            if not word:
                continue
            key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
            lines.setdefault(key, []).append((data["left"][i], data["top"][i], word))

        page_words = []
        for items in lines.values():
            items.sort(key=lambda item: item[0])
            line_text = " ".join(item[2] for item in items).upper()
            page_words.append(line_text)
            is_ret = (
                any(kw in line_text for kw in ("RETURN", "SENDER", "FROM:"))
                and "C2B RETURN" not in line_text
            )
            for match in _UK_PC_RE.findall(line_text):
                if AddressProcessor.is_valid_uk_postcode(match):
                    pc = AddressProcessor.format_uk_postcode(match)
                    if pc not in seen_pcs:
                        seen_pcs.add(pc)
                        line_y = min(item[1] for item in items) / max(1, gray_ocr.shape[0])
                        found.append((is_ret, line_y, pc))

        full_text_upper = "\n".join(page_words)
        if found:
            break

    if not found:
        txt = pytesseract.image_to_string(gray_ocr, config="--oem 3 --psm 11").upper()
        full_text_upper = full_text_upper or txt
        for match in _UK_PC_RE.findall(txt):
            if AddressProcessor.is_valid_uk_postcode(match):
                pc = AddressProcessor.format_uk_postcode(match)
                if pc not in seen_pcs:
                    seen_pcs.add(pc)
                    found.append((False, 0.5, pc))

    has_label_hints = sum(1 for kw in _LABEL_HINT_WORDS if kw in full_text_upper) >= 1
    return found, has_label_hints


def _locate_evri_label_page(input_path):
    """
    Locate the page and upright orientation containing the Evri shipping label.
    Supports single images, multi-page PDFs (e.g. QR page 1 + label page 2),
    and rotated labels inside PDFs (e.g. Temu 90-degree rotated labels).
    Returns: (upright_img, postcode, inverse_rot_code)
    """
    if input_path.lower().endswith(".pdf"):
        pages = _render_pdf_pages(input_path, zoom=4.0)
    else:
        img = cv2.imread(input_path)
        if img is None:
            raise RuntimeError(f"Cannot read image: {input_path}")
        pages = [img]

    best_candidate = None
    # Pass 1: try rot=0 across all pages first (fastest for upright labels),
    # then try rotated orientations across pages if needed.
    for rot_deg, rot_code, inv_code in _ROTATIONS:
        for page_idx, page_img in enumerate(pages):
            rotated = _rotate_img(page_img, rot_code)
            pcs, has_hints = _extract_postcodes_from_img(rotated)
            if pcs:
                non_ret = [p for p in pcs if not p[0]]
                chosen_pc = (non_ret[0] if non_ret else pcs[0])[2]
                if has_hints:
                    return rotated, chosen_pc, inv_code
                if best_candidate is None:
                    best_candidate = (rotated, chosen_pc, inv_code)
        if best_candidate is not None:
            return best_candidate

    # Fallback if no valid UK postcode could be OCR'd
    return pages[0], None, None


class EvriProcessor:
    @staticmethod
    def extract_postcode_ocr(image_path):
        """Extract the delivery UK postcode from an Evri label (image or multi-page PDF)."""
        try:
            _, postcode, _ = _locate_evri_label_page(image_path)
            return postcode
        except Exception as e:
            print(f"⚠️ Evri OCR postcode extraction failed: {e}")
            return None

    @staticmethod
    def process_evri_label(image_path, warehouse, output_path):
        temp_img_path = None
        try:
            print("📦 Processing Evri Label...")
            upright_img, _, inv_rot_code = _locate_evri_label_page(image_path)

            out_dir = os.path.dirname(output_path)
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)

            temp_img_path = output_path + "_upright.jpg"
            cv2.imwrite(temp_img_path, upright_img, [int(cv2.IMWRITE_JPEG_QUALITY), 100])

            result = LabelEditor.replace_address_on_label(temp_img_path, warehouse, output_path)
            if result and os.path.exists(output_path):
                # Restore original page orientation if the label inside PDF was rotated
                if inv_rot_code is not None:
                    edited = cv2.imread(output_path)
                    if edited is not None:
                        restored = _rotate_img(edited, inv_rot_code)
                        cv2.imwrite(output_path, restored, [int(cv2.IMWRITE_JPEG_QUALITY), 100])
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
