"""Генерация контрастных иконок микрофона для системного трея Handy Tray."""
from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
ICONS_DIR = ROOT / "icons"
ICONS_DIR.mkdir(parents=True, exist_ok=True)

STATES = {
    "mic_idle": {
        "bg": (38, 49, 68, 255),       # глубокий сланцево-синий (виден на светлой и тёмной панели)
        "ring": (148, 179, 214, 255),  # мягкая светлая окантовка
        "fg": (248, 250, 252, 255),    # чистый белый микрофон
        "dot": None,
    },
    "mic_recording": {
        "bg": (220, 38, 38, 255),      # яркий красный
        "ring": (254, 202, 202, 255),  # светло-красная окантовка
        "fg": (255, 255, 255, 255),    # белый микрофон
        "dot": None,
    },
    "mic_transcribing": {
        "bg": (217, 119, 6, 255),      # янтарный / оранжевый
        "ring": (253, 230, 138, 255),  # тёплая светлая окантовка
        "fg": (255, 255, 255, 255),    # белый микрофон
        "dot": None,
    },
}


def render_mic_icon(bg, ring, fg, size=256) -> Image.Image:
    # Рисуем в 4x разрешении для чистого сглаживания
    s = size
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # Круглый фон с тонкой окантовкой
    pad = int(s * 0.04)
    ring_w = max(2, int(s * 0.045))
    d.ellipse([pad, pad, s - pad, s - pad], fill=bg, outline=ring, width=ring_w)

    # Капсула микрофона (центр)
    cx = s / 2
    cap_w = s * 0.24
    cap_h = s * 0.36
    cap_top = s * 0.20
    cap_left = cx - cap_w / 2
    cap_right = cx + cap_w / 2
    cap_bottom = cap_top + cap_h
    d.rounded_rectangle(
        [cap_left, cap_top, cap_right, cap_bottom],
        radius=cap_w / 2,
        fill=fg,
    )

    # Дуга держателя микрофона (U-образная)
    stroke = max(3, int(s * 0.068))
    arc_w = s * 0.44
    arc_h = s * 0.38
    arc_left = cx - arc_w / 2
    arc_right = cx + arc_w / 2
    arc_top = s * 0.28
    arc_bottom = arc_top + arc_h
    d.arc(
        [arc_left, arc_top, arc_right, arc_bottom],
        start=0,
        end=180,
        fill=fg,
        width=stroke,
    )
    # Скруглённые концы дуги
    r_cap = stroke / 2
    arc_mid_y = (arc_top + arc_bottom) / 2
    for x_end in (arc_left + stroke / 2, arc_right - stroke / 2):
        d.ellipse(
            [x_end - r_cap, arc_mid_y - r_cap, x_end + r_cap, arc_mid_y + r_cap],
            fill=fg,
        )

    # Ножка и основание
    stem_top = arc_bottom - stroke * 0.6
    stem_bottom = s * 0.79
    d.line([(cx, stem_top), (cx, stem_bottom)], fill=fg, width=stroke)

    base_w = s * 0.28
    d.rounded_rectangle(
        [cx - base_w / 2, stem_bottom - stroke / 2, cx + base_w / 2, stem_bottom + stroke / 2],
        radius=stroke / 2,
        fill=fg,
    )

    return img


def main():
    preview_imgs = []
    for name, cfg in STATES.items():
        master = render_mic_icon(cfg["bg"], cfg["ring"], cfg["fg"], size=256)
        ico_path = ICONS_DIR / f"{name}.ico"
        master.save(
            ico_path,
            format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64)],
        )
        preview_imgs.append(master.resize((96, 96), Image.Resampling.LANCZOS))
        print(f"Saved {ico_path}")

    # Превью на тёмном и светлом фоне для визуальной проверки
    sheet = Image.new("RGBA", (360, 240), (30, 30, 30, 255))
    draw = ImageDraw.Draw(sheet)
    draw.rectangle([0, 120, 360, 240], fill=(240, 240, 240, 255))
    for i, im in enumerate(preview_imgs):
        x = 24 + i * 110
        sheet.paste(im, (x, 12), im)
        sheet.paste(im, (x, 132), im)
    preview_path = ICONS_DIR / "icons_preview.png"
    sheet.save(preview_path)
    print(f"Saved preview {preview_path}")


if __name__ == "__main__":
    main()
