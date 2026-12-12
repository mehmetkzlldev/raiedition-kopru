"""rai.ico: mat siyah yuvarlak kare üstünde parlayan el yazısı 'R'. Pillow ile üretilir."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFilter, ImageFont

OUT = Path(__file__).resolve().parent.parent / "rai.ico"
FONT = r"C:\Windows\Fonts\segoescb.ttf"  # Segoe Script Bold


def draw(size: int) -> Image.Image:
    S = 1024  # büyük çiz, sonra küçült
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    pad, rad = int(S * .04), int(S * .23)
    # gövde: hafif üstten aydınlanan mat siyah
    body = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    bd = ImageDraw.Draw(body)
    for i in range(48):
        k = i / 47
        c = int(26 - 20 * k)
        bd.rounded_rectangle([pad, pad + int((S - 2 * pad) * k * .55), S - pad, S - pad], rad, fill=(c, c, c + 2, 255))
    img.alpha_composite(body)
    d.rounded_rectangle([pad, pad, S - pad - 1, S - pad - 1], rad, outline=(255, 255, 255, 46), width=max(6, S // 110))
    # harf + parıltı
    font = ImageFont.truetype(FONT, int(S * .66))
    txt = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    td = ImageDraw.Draw(txt)
    l, t, r, b = td.textbbox((0, 0), "R", font=font)
    x, y = (S - (r - l)) / 2 - l, (S - (b - t)) / 2 - t + S * .02
    td.text((x, y), "R", font=font, fill=(255, 255, 255, 255))
    glow = txt.filter(ImageFilter.GaussianBlur(S * .035))
    halo = txt.filter(ImageFilter.GaussianBlur(S * .09))
    for layer, a in ((halo, .55), (glow, .9)):
        px = layer.getchannel("A").point(lambda v: int(v * a))
        layer.putalpha(px)
        img.alpha_composite(layer)
    img.alpha_composite(txt)
    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    sizes = [16, 20, 24, 32, 40, 48, 64, 128, 256]
    big = draw(256)
    big.save(OUT, format="ICO", sizes=[(s, s) for s in sizes], append_images=[draw(s) for s in sizes if s != 256])
    big.save(OUT.with_suffix(".png"))
    print("yazıldı:", OUT)
