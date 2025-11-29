import os
from pathlib import Path
import subprocess
import json
import xml.etree.ElementTree as ET
import html
import re

# --- Configuration ---
MOVIE_EXTENSIONS = {".mkv", ".mp4", ".avi", ".mov"}
QUALITY_THRESHOLDS = {"LQ": 0.07, "MQ": 0.13, "HQ": 0.22}
ARTICLES = {"a", "an", "the", "le", "la", "les", "el", "los", "las", "il", "das"}
QUALITY_EMOJIS = {"LQ": "🟧", "MQ": "🟨", "HQ": "🟩", "Unknown": "⬜"}

BASE_DIR = Path("/mnt/gdrive/Notes/Movies")
CACHE_FILE = BASE_DIR / "video_cache.json"
MD_REPORT_FILE = BASE_DIR / "Movie Database.md"
JSON_REPORT_FILE = BASE_DIR / "movie_database.json"
VIDEO_DIR = "/data/media/Movies"


def get_file_hash(path):
    """Create a unique signature based on size + modified time."""
    stat = os.stat(path)
    return f"{stat.st_size}-{int(stat.st_mtime)}"


def load_cache():
    if os.path.exists(CACHE_FILE):
        with open(CACHE_FILE, "r") as f:
            return json.load(f)
    return {}


def save_cache(cache):
    with open(CACHE_FILE, "w") as f:
        json.dump(cache, f, indent=2)


def _parse_fps(fps_str):
    try:
        num, den = str(fps_str).split("/")
        return float(num) / float(den) if float(den) != 0 else 0
    except Exception:
        try:
            return float(fps_str)
        except Exception:
            return 0


def parse_nfo(nfo_path):
    """Parse a Jellyfin/Kodi NFO XML file and extract relevant info."""
    try:
        tree = ET.parse(nfo_path)
        root = tree.getroot()
        title = root.findtext("title", default=nfo_path.stem)
        year = root.findtext("year", default="")
        width = int(root.findtext(".//streamdetails/video/width", default="0"))
        height = int(root.findtext(".//streamdetails/video/height", default="0"))
        codec = root.findtext(".//streamdetails/video/codec", default="Unknown")
        bitrate = int(root.findtext(".//streamdetails/video/bitrate", default="0"))
        fps = float(root.findtext(".//streamdetails/video/framerate", default="0") or 0)
        aspect_ratio = (
            root.findtext(".//streamdetails/video/aspect", default="")
            or root.findtext("aspectratio", default="")
        )

        return {
            "title": title.strip(),
            "year": year.strip(),
            "width": width,
            "height": height,
            "codec": codec,
            "bitrate": bitrate,
            "fps": fps,
            "aspect_ratio": aspect_ratio.strip(),
        }
    except Exception as e:
        print(f"⚠️ Failed to parse {nfo_path}: {e}")
        return None


def list_movies_from_nfo(directory):
    """Iterate through all .nfo files in the given directory and build movie data."""
    movies = {}
    for file in os.listdir(directory):
        if not file.lower().endswith(".nfo"):
            continue

        nfo_path = Path(directory) / file
        info = parse_nfo(nfo_path)
        if not info:
            continue

        qual_str = classify_quality(info)
        raw_title = info["title"].strip()
        sort_key = build_sort_key(raw_title)
        display = f"{raw_title} ({info['year']})" if info["year"] else raw_title
        res = classify_resolution_string(info["height"])
        rating = f"{res}{QUALITY_EMOJIS.get(qual_str, '')}"
        aspect = classify_aspect_ratio(info["width"], info["height"], info.get("aspect_ratio"))

        movies[display] = {
            "path": str(nfo_path),
            "rating": rating,
            "metadata": info,
            "sort_key": sort_key,
            "aspect": aspect,
        }

    return dict(sorted(movies.items(), key=lambda x: x[1]["sort_key"]))


def analyze_with_cache(file_path, cache):
    sig = get_file_hash(file_path)
    if file_path in cache and cache[file_path].get("sig") == sig:
        entry = cache[file_path]
        return entry["rating"], entry.get("metadata", {})

    metadata = run_ffprobe(file_path)
    if not metadata:
        rating = "Unknown"
        res_str = "Unknown"
        qual_str = "Unknown"
    else:
        width = metadata.get("width", 0)
        height = metadata.get("height", 0)
        res_str = classify_resolution_string(height)
        qual_str = classify_quality(metadata)
        rating = f"{res_str}{QUALITY_EMOJIS.get(qual_str, '')}"

    cache[file_path] = {"sig": sig, "rating": rating, "metadata": metadata or {}}
    return rating, metadata or {}


def classify_resolution_string(height):
    """Return string label based on vertical resolution."""
    if height >= 1800:
        return "4K"
    elif height >= 800:
        return "1080p"
    elif height >= 500:
        return "720p"
    else:
        return "SD"


def _parse_aspect_value(value):
    """Parse strings like '1.85:1' or '2.39' into a float ratio."""
    if not value:
        return None
    try:
        text = str(value).strip().lower().replace(" ", "")
        if ":" in text:
            num, den = text.split(":", 1)
            num_f = float(num)
            den_f = float(den) if den else 1.0
            return num_f / den_f if den_f else None
        return float(text)
    except Exception:
        return None


def classify_aspect_ratio(width, height, aspect_hint=None):
    """Classify frame aspect as Full Frame vs Widescreen using metadata or NFO aspect hints."""
    ratio = _parse_aspect_value(aspect_hint)

    if ratio is None:
        try:
            w = int(width or 0)
            h = int(height or 0)
            ratio = (w / h) if (w > 0 and h > 0) else None
        except Exception:
            ratio = None

    if ratio is None:
        return "Unknown"

    # Treat anything narrower than ~16:10 as Full Frame (covers letterboxed-in-frame cases).
    return "Widescreen" if ratio >= 1.6 else "Full Frame"


def run_ffprobe(file_path):
    """Run ffprobe and return JSON metadata with best-effort bitrate."""
    try:
        result = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height,bit_rate,avg_frame_rate",
                "-show_entries",
                "format=duration,bit_rate",
                "-of",
                "json",
                file_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        data = json.loads(result.stdout)
        if not data.get("streams"):
            return None

        stream = data["streams"][0]
        format_data = data.get("format", {})

        # Fallback 1: container bitrate
        if not stream.get("bit_rate") and format_data.get("bit_rate"):
            stream["bit_rate"] = format_data["bit_rate"]

        # Fallback 2: estimate bitrate from filesize and duration
        if not stream.get("bit_rate") and format_data.get("duration"):
            try:
                size = os.path.getsize(file_path)
                duration = float(format_data["duration"])
                est_bitrate = int((size * 8) / duration)  # bits per second
                stream["bit_rate"] = str(est_bitrate)
            except Exception:
                pass

        return stream
    except Exception as e:
        print(f"ffprobe failed on {file_path}: {e}")
        return None


def classify_quality(metadata):
    """Resolution-aware, slightly relaxed quality thresholds."""
    try:
        bitrate = int(metadata.get("bit_rate") or metadata.get("bitrate") or 0)
        width = metadata.get("width", 0)
        height = metadata.get("height", 0)
        fps = (
            metadata.get("fps")
            or _parse_fps(metadata.get("avg_frame_rate", "0/1"))
            or 24
        )

        if not width or not height:
            return "Unknown"

        # --- Resolution-specific thresholds ---
        if height < 700:
            thresholds = {"LQ": 0.04, "MQ": 0.08, "HQ": 0.14}
        elif height < 1000:
            thresholds = {"LQ": 0.05, "MQ": 0.10, "HQ": 0.16}
        elif height < 2000:
            thresholds = {"LQ": 0.06, "MQ": 0.11, "HQ": 0.20}
        else:
            thresholds = {"LQ": 0.09, "MQ": 0.16, "HQ": 0.28}

        # --- SD bitrate floor ---
        if height < 700 and bitrate > 3_000_000:
            return "HQ"

        if not bitrate:
            return "Unknown"

        bpp = bitrate / (width * height * fps)

        if bpp < thresholds["LQ"]:
            return "LQ"
        elif bpp < thresholds["MQ"]:
            return "MQ"
        else:
            return "HQ"

    except Exception:
        return "Unknown"


def count_resolutions(movies):
    """Count how many movies fall into each resolution category."""
    counts = {"SD": 0, "720p": 0, "1080p": 0, "4K": 0}
    for info in movies.values():
        r = info["rating"]
        for res in counts:
            if res in r:
                counts[res] += 1
                break
    return counts


def build_sort_key(title):
    """Generate a sort key from an exact title without altering its display form."""
    words = title.split()
    if words and words[0].lower() in ARTICLES:
        words = words[1:]
    return " ".join(words).lower()


def normalize_title(filename):
    """
    Normalize a movie title for display and sorting:
    - Replace underscores and dots with spaces
    - Preserve internal apostrophes (don’t make Lampoon'S)
    - Move leading article to the end
    - Generate a lowercase sort key
    """
    name = Path(filename).stem
    name = re.sub(r"[._]+", " ", name).strip()

    # Use a smarter capitalization approach: only capitalize the first letter of each word
    # if it isn’t part of an internal apostrophe.
    def smart_cap(word):
        if "'" in word:
            parts = word.split("'")
            return parts[0].capitalize() + "'" + "'".join(parts[1:])
        return word.capitalize()

    words = [smart_cap(w) for w in name.split()]
    name = " ".join(words)

    if words and words[0].lower() in ARTICLES:
        article = words.pop(0)
        display_title = " ".join(words) + f", {article.capitalize()}"
        sort_key = " ".join(words).lower()
    else:
        display_title = name
        sort_key = name.lower()

    return display_title, sort_key


def list_movies(directory):
    """Scan directory (no recursion) and return dict of movie info."""
    cache = load_cache()
    movies = {}

    for file in os.listdir(directory):
        file_path = Path(directory) / file
        if not file_path.is_file() or file_path.suffix.lower() not in MOVIE_EXTENSIONS:
            continue

        display, sort_key = normalize_title(file)
        rating, metadata = analyze_with_cache(str(file_path), cache)
        aspect = classify_aspect_ratio(
            metadata.get("width"),
            metadata.get("height"),
            metadata.get("display_aspect_ratio") or metadata.get("aspect_ratio"),
        )
        movies[display] = {
            "path": str(file_path),
            "rating": rating,
            "metadata": metadata,
            "aspect": aspect,
        }

    save_cache(cache)
    return dict(sorted(movies.items(), key=lambda x: x[0].lower()))


def write_markdown_report(movies, output_path=MD_REPORT_FILE):
    counts = count_resolutions(movies)
    with open(output_path, "w", encoding="utf-8") as f:
        total = sum(counts.values())
        f.write("# 🎬 Movie Library Report\n\n")
        f.write(
            f"📊 **Totals** — SD: {counts['SD']} | 720p: {counts['720p']} | "
            f"1080p: {counts['1080p']} | 4K: {counts['4K']} | **Total: {total}**\n\n"
        )
        f.write("| Title | Quality | Format |\n|-------|---------|---------|\n")
        for title, info in movies.items():
            aspect = info.get("aspect", "Unknown")
            f.write(f"| {title} | `{info['rating']}` | {aspect} |\n")


def write_json_report(movies, output_path=JSON_REPORT_FILE):
    """Write JSON summary for automation or dashboards."""
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(movies, f, indent=2)


def write_html_report(output_path, template_path, movies, totals):
    """
    Write an HTML version of the movie database report using an external template.
    No external libraries required.
    """
    # Build HTML manually
    total_count = sum(totals.values())
    header_html = (
        f"<h1>🎬 Movie Library Report</h1>\n"
        f"<p>📊 <strong>Totals</strong> — "
        f"SD: {totals['SD']} | 720p: {totals['720p']} | "
        f"1080p: {totals['1080p']} | 4K: {totals['4K']} | "
        f"<strong>Total: {total_count}</strong></p>\n"
    )

    table_rows = "\n".join(
        f"<tr><td>{html.escape(title)}</td>"
        f"<td><code>{info['rating']}</code></td>"
        f"<td>{html.escape(info.get('aspect', 'Unknown'))}</td></tr>"
        for title, info in movies.items()
    )

    table_html = (
        "<table>"
        "<thead><tr><th>Title</th><th>Quality</th><th>Format</th></tr></thead>"
        f"<tbody>{table_rows}</tbody></table>"
    )

    # Load external template
    with open(template_path, "r", encoding="utf-8") as f:
        template = f.read()

    # Insert content into template
    html_content = template.replace("{{CONTENT}}", header_html + table_html)

    # Write output
    with open(output_path, "w", encoding="utf-8") as f:
        f.write(html_content)


def main():
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    movies = list_movies_from_nfo(VIDEO_DIR)

    # --- Generate counts for totals ---
    totals = count_resolutions(movies)

    # --- Write outputs ---
    write_markdown_report(movies)
    write_json_report(movies)
    template_path = BASE_DIR / "template.html"
    html_path = BASE_DIR / "Movie Database.html"
    write_html_report(html_path, template_path, movies, totals)

    print(f"\n✅ Scan complete: {len(movies)} movies processed.")
    print(f"📄 Markdown report: {MD_REPORT_FILE}")
    print(f"🧾 JSON report: {JSON_REPORT_FILE}")
    print(f"🌐 HTML report: {html_path}")


if __name__ == "__main__":
    main()
