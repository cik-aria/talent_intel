"""
face_check.py — reject candidate photos that aren't a single clear headshot.

Two independent gates, both required to accept a candidate:
  1. Domain blocklist — known stock-photo/illustration/wallpaper/e-commerce
     sites can never legitimately be a specific person's headshot. Checked
     first since it's free (no download) and catches cases the face
     detector alone misses -- e.g. a stock illustration of a food dish
     that Haar-cascade false-positived as "1 face" (textured/contrasty
     non-face content can trigger the cascade; confirmed live on
     ac-illust.com).
  2. Face count — the downloaded image must contain exactly one detected
     face. Doesn't verify WHO is in the photo (no reference photo exists
     to match against for a person who currently has none) — only that
     it's a single-person image, not a logo/landscape or a group/board
     photo saved as if it were one person's headshot.

Uses OpenCV's bundled Haar-cascade frontal-face detector — no model
download, no dlib/cmake build, just `pip install opencv-python-headless`.
"""

from urllib.parse import urlparse

import numpy as np

try:
    import cv2
except ImportError:
    cv2 = None

_detector = None

# Domains that can never legitimately host a specific person's headshot.
# Matched as a substring of the hostname.
JUNK_DOMAIN_PATTERNS = [
    # stock/generic image marketplaces
    "shutterstock", "istockphoto", "gettyimages", "pexels", "unsplash",
    "pixabay", "freepik", "123rf", "dreamstime", "depositphotos", "alamy",
    "canva.com", "vecteezy", "flaticon", "stock.adobe",
    "ac-illust", "illust-ac", "irasutoya", "pngtree", "vectorstock",
    "clipart", "stockvault", "rawpixel", "pond5", "bigstockphoto",
    # wallpaper sites
    "wallpaperaccess", "wallpapercave", "wallpaperflare", "hdwallpaper",
    "wallpapersafari",
    # e-commerce / marketplace
    "amazon.", "ebay.", "etsy.", "redbubble", "aliexpress", "shopee.",
    "lazada.",
    # personal/free blog-hosting platforms -- never a corporate headshot
    # source (confirmed hit: a Japanese personal blog photo of an
    # unrelated young woman assigned to a 78-year-old male director)
    "hatena", "blogspot", "ameblo", "livedoor", "tumblr", "fc2.com",
    "seesaa", "weebly", "wixsite", "blogger.com", "goo.ne.jp",
    # travel / lifestyle / unrelated content (confirmed hits: a Greek
    # island travel blog, a property listing site)
    "tripadvisor", "greekboston",
]


def is_junk_domain(url: str) -> bool:
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return False
    return any(p in host for p in JUNK_DOMAIN_PATTERNS)


def available() -> bool:
    return cv2 is not None


def _get_detector():
    global _detector
    if _detector is None:
        cascade_path = cv2.data.haarcascades + "haarcascade_frontalface_default.xml"
        _detector = cv2.CascadeClassifier(cascade_path)
    return _detector


def count_faces(image_bytes: bytes) -> int:
    """Return the number of faces detected, or -1 if the bytes aren't a
    decodable image."""
    if cv2 is None or not image_bytes:
        return -1
    arr = np.frombuffer(image_bytes, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return -1
    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    gray = cv2.equalizeHist(gray)
    faces = _get_detector().detectMultiScale(
        gray, scaleFactor=1.1, minNeighbors=6, minSize=(40, 40)
    )
    if len(faces) == 0:
        return 0
    # Haar cascades occasionally throw a small spurious box (a tie knot,
    # a shirt pattern) alongside the real, much larger face. Drop boxes
    # under 40% of the largest detected face's area before counting --
    # a real second person in a group photo is comparable in size to the
    # first, so this only filters noise, not genuine multi-face photos.
    areas = [w * h for (_, _, w, h) in faces]
    largest = max(areas)
    return sum(1 for a in areas if a >= 0.4 * largest)


def fetch_and_check_face(url: str, headers: dict | None = None,
                          timeout: int = 10, max_bytes: int = 8_000_000) -> tuple:
    """Download url and check it has exactly one face.

    Returns (ok, face_count). ok is False on any download/decode error, a
    blocklisted domain (face_count -2), or when face_count != 1."""
    if cv2 is None:
        return False, -1
    if is_junk_domain(url):
        return False, -2
    try:
        import requests
        r = requests.get(url, headers=headers, timeout=timeout, stream=True)
        if r.status_code >= 400:
            return False, -1
        content = r.raw.read(max_bytes + 1, decode_content=True)
        if len(content) > max_bytes:
            return False, -1
    except Exception:
        return False, -1
    n = count_faces(content)
    return (n == 1), n
