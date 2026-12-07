import os
import re
import shutil
import cv2
import numpy as np
import pytesseract
from PIL import Image, ImageDraw, ImageFont
from address_processor import AddressProcessor

if shutil.which("tesseract"):
    pytesseract.pytesseract.tesseract_cmd = "tesseract"
elif os.path.exists(r"C:\Program Files\Tesseract-OCR\tesseract.exe"):
    pytesseract.pytesseract.tesseract_cmd = r"C:\Program Files\Tesseract-OCR\tesseract.exe"

_UK_PC_RE = re.compile(r"\b([A-Z]{1,2}[0-9][A-Z0-9]?\s*[0-9][A-Z]{2})\b")
_STOP_LINE_KEYWORDS = (
    "EVRI", "HERMES", "PARCEL", "TRACK", "COURIER", "WEIGHT", "KG",
    "RETURN", "SENDER", "FROM:", "DELIVERY:", "TO:", "SERVICE", "DAY",
    "STANDARD", "NEXT DAY", "SIGNATURE", "POSTAGE",
)


class LabelEditor:

    @staticmethod
    def _get_font(bold=False, size=14):
        """Cross-platform font loader with fallback."""
        if bold:
            candidates = [
                "C:/Windows/Fonts/arialbd.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
                "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
                "arialbd.ttf",
            ]
        else:
            candidates = [
                "C:/Windows/Fonts/arial.ttf",
                "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
                "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
                "arial.ttf",
            ]
        for path in candidates:
            if os.path.exists(path):
                try:
                    return ImageFont.truetype(path, size)
                except Exception:
                    continue
        try:
            return ImageFont.truetype("arial.ttf", size)
        except Exception:
            return ImageFont.load_default()

    @staticmethod
    def _group_ocr_lines(gray):
        data = pytesseract.image_to_data(
            gray,
            config="--oem 3 --psm 6",
            output_type=pytesseract.Output.DICT,
        )
        raw_lines = {}
        for i, raw_text in enumerate(data["text"]):
            word = raw_text.strip()
            if not word:
                continue
            conf_raw = str(data["conf"][i])
            conf = int(conf_raw) if conf_raw.lstrip("-").isdigit() else 0
            if conf < 20:
                continue
            key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
            x1 = data["left"][i]
            y1 = data["top"][i]
            x2 = x1 + data["width"][i]
            y2 = y1 + data["height"][i]
            raw_lines.setdefault(key, []).append((x1, y1, x2, y2, word))

        lines = []
        for words in raw_lines.values():
            words.sort(key=lambda item: item[0])
            lines.append({
                "x1": min(item[0] for item in words),
                "y1": min(item[1] for item in words),
                "x2": max(item[2] for item in words),
                "y2": max(item[3] for item in words),
                "text": " ".join(item[4] for item in words),
            })
        lines.sort(key=lambda item: item["y1"])
        return lines

    @staticmethod
    def _find_horizontal_dividers(gray):
        h, w = gray.shape
        row_dark = np.sum(gray < 160, axis=1)
        dividers = []
        for y in range(h):
            if row_dark[y] > w * 0.45:
                if not dividers or y - dividers[-1] > 12:
                    dividers.append(y)
        return dividers

    @staticmethod
    def _find_enclosed_box(gray, pc_line, above_div, below_div):
        """
        If the postcode sits inside a bordered table/box (common on Evri labels),
        detect its exact inner (x1, y1, x2, y2) boundaries so borders and adjacent
        columns (e.g. '34 NRC / C2B Return') are never touched.
        """
        h, w = gray.shape
        span_y1 = max(above_div, pc_line["y1"] - max(20, int(h * 0.06)))
        span_y2 = min(below_div, pc_line["y2"] + max(10, int(h * 0.02)))
        if span_y2 <= span_y1 + 5:
            return None

        band = gray[span_y1:span_y2, :]
        col_dark = np.mean(band < 160, axis=0)

        left_border = None
        for x in range(pc_line["x1"] - 1, -1, -1):
            if col_dark[x] > 0.80:
                left_border = x
                break

        right_border = None
        for x in range(pc_line["x2"] + 1, w):
            if col_dark[x] > 0.80:
                right_border = x
                break

        if left_border is None or right_border is None:
            return None
        if right_border - left_border < max(80, int(w * 0.25)):
            return None

        # Scan horizontally strictly between left_border and right_border for top/bottom box edges
        inner_slice = gray[:, left_border + 2:right_border - 1]
        if inner_slice.shape[1] < 20:
            return None
        row_dark = np.mean(inner_slice < 160, axis=1)

        top_border = None
        for y in range(pc_line["y1"] - 1, max(0, above_div - 5), -1):
            if row_dark[y] > 0.75:
                top_border = y
                break

        bottom_border = None
        for y in range(pc_line["y2"] + 1, min(h, below_div + 5)):
            if row_dark[y] > 0.75:
                bottom_border = y
                break

        if top_border is None:
            top_border = above_div
        if bottom_border is None:
            bottom_border = below_div

        # Skip past multi-pixel line thickness on top/bottom/left/right
        while left_border + 1 < right_border and col_dark[left_border + 1] > 0.80:
            left_border += 1
        while right_border - 1 > left_border and col_dark[right_border - 1] > 0.80:
            right_border -= 1
        while top_border + 1 < bottom_border and row_dark[top_border + 1] > 0.75:
            top_border += 1
        while bottom_border - 1 > top_border and row_dark[bottom_border - 1] > 0.75:
            bottom_border -= 1

        if (bottom_border - top_border) < 40 or (right_border - left_border) < 80:
            return None

        return left_border + 3, top_border + 3, right_border - 3, bottom_border - 3

    @staticmethod
    def _find_evri_address_box(img):
        """Locate the delivery address block on an Evri label using OCR postcode anchoring."""
        h, w = img.shape[:2]
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        lines = LabelEditor._group_ocr_lines(gray)
        dividers = LabelEditor._find_horizontal_dividers(gray)

        postcode_idx = None
        for idx, line in enumerate(lines):
            upper = line["text"].upper()
            if any(kw in upper for kw in ("RETURN", "SENDER", "FROM:")) and "C2B RETURN" not in upper:
                continue
            for m in _UK_PC_RE.findall(upper):
                if AddressProcessor.is_valid_uk_postcode(m):
                    postcode_idx = idx
                    break
            if postcode_idx is not None:
                break

        if postcode_idx is None:
            # Fallback to largest middle box if dividers exist, else safe upper-mid zone
            mid_dividers = [y for y in dividers if int(h * 0.12) < y < int(h * 0.78)]
            if len(mid_dividers) >= 2:
                gaps = [(mid_dividers[i + 1] - mid_dividers[i], mid_dividers[i], mid_dividers[i + 1]) for i in range(len(mid_dividers) - 1)]
                _, top_d, bot_d = max(gaps, key=lambda g: g[0])
                return int(w * 0.04), top_d + 4, int(w * 0.96), bot_d - 4
            return int(w * 0.05), int(h * 0.18), int(w * 0.95), int(h * 0.38)

        pc_line = lines[postcode_idx]
        pc_h = max(12, pc_line["y2"] - pc_line["y1"])

        # Find nearest enclosing horizontal dividers around the postcode line
        above_div = max([d for d in dividers if d < pc_line["y1"]], default=4)
        below_div = min([d for d in dividers if d > pc_line["y2"]], default=h - 4)

        # First check if the postcode lives inside a bordered Destination box
        enclosed = LabelEditor._find_enclosed_box(gray, pc_line, above_div, below_div)
        if enclosed is not None:
            return enclosed

        # Collect up to 5 contiguous address lines above the postcode
        block_lines = [pc_line]
        prev_line = pc_line
        for idx in range(postcode_idx - 1, max(-1, postcode_idx - 7), -1):
            cand = lines[idx]
            if cand["y2"] <= above_div:
                break
            vert_gap = prev_line["y1"] - cand["y2"]
            if vert_gap > pc_h * 2.2:
                break
            horiz_overlap = min(cand["x2"], prev_line["x2"]) - max(cand["x1"], prev_line["x1"])
            if horiz_overlap < -int(w * 0.15):
                continue
            cand_up = cand["text"].upper().strip()
            if any(kw in cand_up for kw in _STOP_LINE_KEYWORDS) and len(cand_up) <= 22:
                break
            block_lines.append(cand)
            prev_line = cand

        pad_x = max(8, int(w * 0.02))
        pad_y = max(6, int(pc_h * 0.35))
        x1 = max(6, min(l["x1"] for l in block_lines) - pad_x)
        y1 = max(above_div + 3, min(l["y1"] for l in block_lines) - pad_y)
        x2 = min(w - 6, max(l["x2"] for l in block_lines) + pad_x)
        y2 = min(below_div - 3, max(l["y2"] for l in block_lines) + pad_y)

        # Respect any right-hand OCR text column inside the same vertical band
        right_limit = w - 6
        for other in lines:
            if other in block_lines:
                continue
            if other["y2"] > y1 and other["y1"] < y2 and other["x1"] > x2:
                right_limit = min(right_limit, other["x1"] - 6)

        x2 = min(right_limit, max(x2, x1 + int(w * 0.45)))
        y2 = max(y2, min(below_div - 3, y1 + int(h * 0.14)))
        return x1, y1, x2, y2

    @staticmethod
    def _build_address_lines(new_address_data):
        name = (new_address_data.get("name") or new_address_data.get("company_name") or "").strip()
        raw_addr = (new_address_data.get("street") or new_address_data.get("address") or "").strip()
        city = (new_address_data.get("city") or "").strip()
        postcode = (new_address_data.get("postcode") or "").strip().upper()

        parts = [p.strip() for p in raw_addr.split(",") if p.strip()]
        if city:
            lines = [name, raw_addr, city, postcode]
        elif len(parts) >= 2:
            lines = [name, ", ".join(parts[:-1]), parts[-1], postcode]
        elif len(parts) == 1:
            lines = [name, parts[0], postcode]
        else:
            lines = [name, postcode]
        return [l for l in lines if l]

    @staticmethod
    def _fit_wrapped_lines(draw, lines, max_w, max_h, start_font_size):
        """Wrap and scale address lines so they never overflow the target box."""
        for size in range(start_font_size, 9, -1):
            font = LabelEditor._get_font(bold=False, size=size)
            wrapped = []
            for line in lines:
                words = line.split()
                if not words:
                    continue
                cur = words[0]
                for word in words[1:]:
                    trial = f"{cur} {word}"
                    bbox = draw.textbbox((0, 0), trial, font=font)
                    if (bbox[2] - bbox[0]) <= max_w:
                        cur = trial
                    else:
                        wrapped.append(cur)
                        cur = word
                wrapped.append(cur)

            line_step = int(size * 1.35)
            total_h = len(wrapped) * line_step
            too_wide = any((draw.textbbox((0, 0), wl, font=font)[2] - draw.textbbox((0, 0), wl, font=font)[0]) > max_w for wl in wrapped)
            if total_h <= max_h and not too_wide:
                return font, wrapped, line_step

        font = LabelEditor._get_font(bold=False, size=10)
        return font, lines, 14

    @staticmethod
    def replace_address_on_label(image_path, new_address_data, output_path):
        """Replace the delivery address cleanly inside the detected Evri address box."""
        img = cv2.imread(image_path)
        if img is None:
            print("❌ Error: Image not found in LabelEditor")
            return None

        h, w = img.shape[:2]
        x1, y1, x2, y2 = LabelEditor._find_evri_address_box(img)

        cv2.rectangle(img, (x1, y1), (x2, y2), (255, 255, 255), -1)

        img_pil = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
        draw = ImageDraw.Draw(img_pil)

        lines = LabelEditor._build_address_lines(new_address_data)
        pad = max(6, int(w * 0.012))
        avail_w = max(40, (x2 - x1) - 2 * pad)
        avail_h = max(30, (y2 - y1) - 2 * pad)
        start_font = max(12, int(w * 0.030))

        font, fitted_lines, line_step = LabelEditor._fit_wrapped_lines(
            draw, lines, avail_w, avail_h, start_font
        )

        cur_y = y1 + pad
        for line in fitted_lines:
            draw.text((x1 + pad, cur_y), line, fill="black", font=font)
            cur_y += line_step

        out_dir = os.path.dirname(output_path)
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
        img = cv2.cvtColor(np.array(img_pil), cv2.COLOR_RGB2BGR)
        cv2.imwrite(output_path, img, [int(cv2.IMWRITE_JPEG_QUALITY), 100])
        print(f"✅ Evri address replaced cleanly at box ({x1}, {y1}, {x2}, {y2}).")
        return output_path
