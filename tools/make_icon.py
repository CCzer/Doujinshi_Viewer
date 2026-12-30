"""生成桌面版图标（assets/icon.ico）。只需要在改图标时运行一次。"""

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
SIZE = 512


def draw_icon():
    image = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    # 圆角背景
    draw.rounded_rectangle((16, 16, SIZE - 16, SIZE - 16), radius=96, fill=(18, 22, 28, 255))
    draw.rounded_rectangle((16, 16, SIZE - 16, SIZE - 16), radius=96,
                           outline=(43, 52, 64, 255), width=8)

    accent = (142, 232, 204, 255)
    paper = (232, 238, 245, 255)
    shade = (198, 208, 219, 255)

    # 书脊
    draw.rounded_rectangle((244, 150, 268, 372), radius=10, fill=accent)

    # 左页
    draw.polygon([(96, 190), (238, 168), (238, 352), (96, 372)], fill=paper)
    draw.polygon([(96, 190), (140, 196), (140, 366), (96, 372)], fill=shade)
    # 右页
    draw.polygon([(274, 168), (416, 190), (416, 372), (274, 352)], fill=paper)
    draw.polygon([(370, 196), (416, 190), (416, 372), (370, 366)], fill=shade)

    # 页面上几条文字线
    for offset in range(3):
        top = 214 + offset * 42
        draw.rounded_rectangle((128, top, 214, top + 12), radius=6, fill=(150, 162, 176, 255))
        draw.rounded_rectangle((298, top - 10, 384, top + 2), radius=6, fill=(150, 162, 176, 255))

    return image


def main():
    ASSETS.mkdir(parents=True, exist_ok=True)
    icon = draw_icon()
    icon.save(ASSETS / "icon.png")
    icon.save(ASSETS / "icon.ico",
              sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    print("icon written:", ASSETS / "icon.ico")


if __name__ == "__main__":
    main()
