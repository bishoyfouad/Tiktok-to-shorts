#!/usr/bin/env python3
"""
TikTok -> YouTube Shorts Auto-Pipeline (v3.2 - Content ID Evasion via FFmpeg)

SETUP
1. Run: python tiktok_to_shorts.py
   (It will auto-install any new required dependencies like ImageHash and Pillow)
2. Be logged into YouTube in the Brave browser that opens.
"""

import re, sys, time, json, subprocess, os, logging, sqlite3, random
from datetime import datetime
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed

# ================================================================
#  CONFIG
# ================================================================

# What to search for
SEARCH_HASHTAGS = [
    "satisfying", "lifehack", "didyouknow",
    "mindblowing", "motivation", "gymtok",
    "funnyvideos", "animals", "cooking",
    "facts", "storytime", "oddlysatisfying",
]

# Creators to ignore (do not include the @ symbol)
BLOCKED_CREATORS = [
    "spam_account123",
    "annoying_creator",
]

VIDEOS_PER_HASHTAG = 15
MAX_DOWNLOADS_PER_RUN = 10
MAX_PARALLEL_DOWNLOADS = 3
MAX_DURATION_SEC = 59
MIN_LIKES = 10000
MAX_UPLOAD_RETRIES = 3

# --- Content ID Evasion Settings ---
EVADE_CONTENT_ID = True
SPEED_MULTIPLIER = 1.05  # 1.05 = 5% faster (standard for evading detection without sounding weird)

DOWNLOAD_DIR = Path("./tiktok_downloads")
LOG_DIR = Path("./logs")
DB_FILE = Path("pipeline_data.db")

# Configurable Templates
TITLE_TEMPLATE = "{desc} #{tag} #Shorts"
DESC_TEMPLATE = "{desc}\n\nCredit: @{username} on TikTok\n#{tag} #Shorts #YouTubeShorts"

# ================================================================
#  LOGGING SETUP
# ================================================================

LOG_DIR.mkdir(exist_ok=True)
LOG_FILE = LOG_DIR / f"pipeline_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler(sys.stdout)
    ]
)

# ================================================================
#  AUTO-INSTALL
# ================================================================

def _ensure(pkg, import_as=None):
    try:
        __import__(import_as or pkg)
    except ImportError:
        logging.info(f"[setup] installing {pkg}... (this may take a minute)")
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg, "-q"])

for pkg, imp in [
    ("yt-dlp",           "yt_dlp"),
    ("langdetect",       "langdetect"),
    ("selenium",         "selenium"),
    ("ImageHash",        "imagehash"),
    ("Pillow",           "PIL"),
    ("requests",         "requests"),
    ("imageio-ffmpeg",   "imageio_ffmpeg")  # Auto-installs a standalone FFmpeg binary!
]:
    _ensure(pkg, imp)

import yt_dlp
import requests
import imagehash
import imageio_ffmpeg
from PIL import Image
from io import BytesIO
from langdetect import detect, LangDetectException
from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.keys import Keys

# Get path to the standalone FFmpeg executable that imageio-ffmpeg downloaded
FFMPEG_EXE = imageio_ffmpeg.get_ffmpeg_exe()

# Normalize blocked creators list to lowercase
BLOCKED_CREATORS = [c.lower() for c in BLOCKED_CREATORS]

# ================================================================
#  HELPER FUNCTIONS & DATABASE
# ================================================================

def human_sleep(min_s=1.5, max_s=4.0):
    """Randomized human-like delay to avoid bot detection."""
    time.sleep(random.uniform(min_s, max_s))

def init_db():
    """Initializes SQLite database and migrates old JSON data if present."""
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute('''CREATE TABLE IF NOT EXISTS uploads 
                        (vid_id TEXT PRIMARY KEY, tag TEXT, title TEXT, thumb_hash TEXT, upload_time TIMESTAMP)''')
        conn.execute('''CREATE TABLE IF NOT EXISTS cache 
                        (vid_id TEXT PRIMARY KEY, title TEXT, username TEXT, last_checked TIMESTAMP)''')
        
    old_log = Path("./uploaded_ids.json")
    if old_log.exists():
        try:
            old_ids = json.loads(old_log.read_text())
            with sqlite3.connect(DB_FILE) as conn:
                for vid in old_ids:
                    conn.execute("INSERT OR IGNORE INTO uploads (vid_id, tag, title, thumb_hash, upload_time) VALUES (?, ?, ?, ?, ?)",
                                 (vid, 'legacy', 'Legacy Upload', '', datetime.now()))
            old_log.unlink()
            logging.info("[db] Migrated legacy JSON to SQLite database.")
        except Exception as e:
            logging.error(f"[db] Migration failed: {e}")

def check_duplicate(vid_id, current_hash_str=None):
    """Checks DB using Hamming distance threshold for perceptual hashes."""
    with sqlite3.connect(DB_FILE) as conn:
        if conn.execute("SELECT 1 FROM uploads WHERE vid_id = ?", (vid_id,)).fetchone():
            return True, "ID already uploaded"
            
        if current_hash_str:
            try:
                current_hash = imagehash.hex_to_hash(current_hash_str)
                rows = conn.execute("SELECT vid_id, thumb_hash FROM uploads WHERE thumb_hash != ''").fetchall()
                for row_vid, row_hash_str in rows:
                    try:
                        row_hash = imagehash.hex_to_hash(row_hash_str)
                        if current_hash - row_hash <= 8:  # Lowered threshold to avoid false positives
                            return True, f"Thumbnail hash match (repost of {row_vid})"
                    except Exception:
                        pass
            except Exception:
                pass
                
    return False, ""

def cache_get(vid_id):
    with sqlite3.connect(DB_FILE) as conn:
        res = conn.execute("SELECT title, username FROM cache WHERE vid_id = ?", (vid_id,)).fetchone()
        return {"title": res[0], "username": res[1]} if res else None

def cache_set(vid_id, title, username):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("INSERT OR REPLACE INTO cache (vid_id, title, username, last_checked) VALUES (?, ?, ?, ?)",
                     (vid_id, title, username, datetime.now()))

def mark_uploaded(vid_id, tag, title, thumb_hash):
    with sqlite3.connect(DB_FILE) as conn:
        conn.execute("INSERT OR REPLACE INTO uploads (vid_id, tag, title, thumb_hash, upload_time) VALUES (?, ?, ?, ?, ?)",
                     (vid_id, tag, title, thumb_hash, datetime.now()))

def compute_thumb_hash(url):
    """Downloads a thumbnail into memory and computes a perceptual hash."""
    try:
        if not url: return ""
        resp = requests.get(url, timeout=5)
        img = Image.open(BytesIO(resp.content))
        return str(imagehash.phash(img))
    except Exception:
        return ""

def _is_english(text):
    if not text or len(text.strip()) < 5:
        return False
    try:
        return detect(text) == "en"
    except LangDetectException:
        return False

def clean_tiktok_desc(desc, username=""):
    if not desc: return ""
    desc = str(desc).strip()
    
    if "TikTok video from" in desc:
        if "“" in desc and "”" in desc:
            desc = desc.split("“", 1)[1].rsplit("”", 1)[0]
        elif '"' in desc:
            parts = desc.split('"')
            if len(parts) >= 3:
                desc = parts[1]
                
    desc = re.sub(r'^.*? on TikTok:? ', '', desc).strip()
    
    if "TikTok - Make Your Day" in desc or desc.lower() in ["tiktok", "video", ""]:
        return ""
    if desc.startswith("TikTok Video"):
        return ""
        
    if username and desc and f"Credit: {username}" not in desc:
        desc = f"{desc}\n\nCredit: {username} on TikTok"
        
    return desc

def format_youtube_meta(desc, tag, username):
    if not desc or desc.startswith("TikTok Video") or "TikTok - Make Your Day" in desc:
        desc = "Trending TikTok Short!"
        
    raw_title = TITLE_TEMPLATE.replace("{tag}", tag).replace("{username}", username)
    base_len = len(raw_title.replace("{desc}", ""))
    avail_len = 100 - base_len
    
    safe_desc = desc.split('\n')[0].strip()
    if len(safe_desc) > avail_len:
        safe_desc = safe_desc[:avail_len-3] + "..."
        
    final_title = raw_title.replace("{desc}", safe_desc).strip()
    final_desc = DESC_TEMPLATE.format(desc=desc, tag=tag, username=username)
    
    return final_title, final_desc

def generate_html_report(results):
    html = """<html><head><title>Auto-Upload Report</title>
    <style>body{font-family:sans-serif; background:#f4f4f9; padding:20px;}
    table{border-collapse:collapse;width:100%;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,0.2);}
    th,td{border:1px solid #ddd;padding:12px;text-align:left;}
    th{background:#333;color:white;}</style></head><body>"""
    
    html += f"<h2>TikTok Pipeline Report - {datetime.now().strftime('%Y-%m-%d %H:%M')}</h2>"
    html += "<table><tr><th>Video ID</th><th>Status</th><th>Details / Reason</th><th>Thumb Hash</th></tr>"
    
    for r in results:
        color = "#d4edda" if r['status'] == "SUCCESS" else "#fff3cd" if r['status'] == "SKIPPED" else "#f8d7da"
        html += f"<tr style='background-color:{color}'><td>{r.get('id', 'N/A')}</td>"
        html += f"<td><strong>{r['status']}</strong></td><td>{r.get('msg', '')}</td><td>{r.get('hash', 'N/A')}</td></tr>"
        
    html += "</table></body></html>"
    
    report_path = LOG_DIR / f"report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.html"
    report_path.write_text(html, encoding="utf-8")
    logging.info(f"[report] Dashboard generated: {report_path.absolute()}")

# ================================================================
#  SELENIUM BROWSER SETUP & CAPTCHA
# ================================================================

def build_driver():
    opts = Options()
    import platform
    if platform.system() == "Windows":
        brave_paths = [
            r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe",
            r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe",
            os.path.join(os.environ.get('LOCALAPPDATA', ''), r"BraveSoftware\Brave-Browser\Application\brave.exe")
        ]
        for p in brave_paths:
            if os.path.exists(p):
                opts.binary_location = p
                break

    bot_profile = os.path.join(os.getcwd(), "BraveBotProfile")
    opts.add_argument(f"--user-data-dir={bot_profile}")
    
    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    opts.add_argument("--window-size=1280,900")
    opts.add_argument("user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
    opts.add_argument("--log-level=3") 
    
    drv = webdriver.Chrome(options=opts)
    drv.execute_script("Object.defineProperty(navigator,'webdriver',{get:()=>undefined})")
    return drv

def wait_for_captcha(driver, timeout=60):
    elapsed = 0
    notified = False
    while elapsed < timeout:
        url = driver.current_url.lower()
        title = driver.title.lower()
        if "verify" not in url and "captcha" not in title:
            if notified:
                logging.info("  [CAPTCHA] Solved! Continuing...")
                human_sleep(2, 4)
            return True
            
        if not notified:
            logging.warning("  [CAPTCHA] Action needed! Please solve the puzzle in the browser...")
            notified = True
            
        time.sleep(3)
        elapsed += 3
        
    logging.error("  [CAPTCHA] Timed out waiting for manual resolution.")
    return False

# ================================================================
#  LOCAL FILE SCANNER
# ================================================================

def get_local_candidates():
    """Finds .mp4 files in the download directory and queues them as candidates."""
    logging.info("\n[local_scan] Checking for existing downloaded videos...")
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    local_candidates = []

    with sqlite3.connect(DB_FILE) as conn:
        uploaded_ids = {row[0] for row in conn.execute("SELECT vid_id FROM uploads").fetchall()}

    for fp in DOWNLOAD_DIR.glob("*.mp4"):
        # Ignore raw unedited files left over from a previous crash
        if fp.name.endswith("_raw.mp4"):
            try:
                fp.unlink()
            except Exception:
                pass
            continue
            
        vid_id = fp.stem

        if vid_id in uploaded_ids:
            logging.info(f"  [CLEANUP] Deleting {fp.name} (already uploaded to YouTube)")
            try:
                fp.unlink()
            except Exception:
                pass
            continue

        cached = cache_get(vid_id)
        username = cached["username"] if cached else ""
        
        clean_username = username.replace("@", "").lower() if username else ""
        if clean_username in BLOCKED_CREATORS:
            logging.info(f"  [CLEANUP] Deleting {fp.name} (from blocked creator: {username})")
            try:
                fp.unlink()
            except Exception:
                pass
            continue

        logging.info(f"  [CACHE] Queuing existing local video: {fp.name}")

        local_candidates.append({
            "id": vid_id,
            "url": f"https://www.tiktok.com/@tiktok/video/{vid_id}",
            "tag": "local_cache",
            "username": username,
            "description": ""
        })

    if local_candidates:
        logging.info(f"[local_scan] Queued {len(local_candidates)} local videos.")
    else:
        logging.info("[local_scan] No valid unuploaded local videos found.")

    return local_candidates

# ================================================================
#  TIKTOK DISCOVERY (LAZY MODE)
# ================================================================

def scrape_hashtag_with_selenium(driver, tag, limit, report_data):
    url = f"https://www.tiktok.com/tag/{tag}"
    logging.info(f"\n[scrape] #{tag}")
    
    driver.get(url)
    if not wait_for_captcha(driver): return []
    human_sleep(2, 3)
    
    results = []
    seen_urls = set()
    scroll_attempts = 0

    while len(results) < limit and scroll_attempts < (limit // 5 + 2):
        try:
            links = driver.find_elements(By.XPATH, "//a[contains(@href, '/video/')]")
            for link in links:
                if len(results) >= limit: break
                vid_url = link.get_attribute("href")
                if vid_url and "?" in vid_url: vid_url = vid_url.split("?")[0]
                if not vid_url or vid_url in seen_urls: continue
                seen_urls.add(vid_url)
                
                vid_id_match = re.search(r'/video/(\d+)', vid_url)
                if not vid_id_match: continue
                vid_id = vid_id_match.group(1)
                
                username_match = re.search(r'(@[\w.-]+)', vid_url)
                username = username_match.group(1) if username_match else ""
                clean_username = username.replace("@", "").lower() if username else ""
                
                # Check blocked creators first
                if clean_username in BLOCKED_CREATORS:
                    report_data.append({"status": "SKIPPED", "id": vid_id, "msg": f"Blocked creator: {username}", "hash": ""})
                    continue
                
                # Deduplicate immediately to save downstream processing
                is_dup, msg = check_duplicate(vid_id)
                if is_dup:
                    report_data.append({"status": "SKIPPED", "id": vid_id, "msg": f"Scrape check: {msg}", "hash": ""})
                    continue
                
                # Append raw without fetching the title page (Lazy mode)
                results.append({"id": vid_id, "url": vid_url, "tag": tag, "username": username, "description": ""})
                
        except Exception as e:
            logging.error(f"  Error extracting links: {e}")
            break
            
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        human_sleep(1.5, 3)
        scroll_attempts += 1

    logging.info(f"  found {len(results)} new potential candidates")
    return results

def resolve_single_title(driver, c):
    """Fetches the real title ONLY when a video has been confirmed successfully downloaded."""
    cached = cache_get(c["id"])
    if cached and cached["title"] and not cached["title"].startswith("TikTok Video"):
        return cached["title"]
        
    logging.info(f"  [cache miss] Resolving real title for {c['id']}")
    driver.get(c['url'])
    if not wait_for_captcha(driver): return f"TikTok Video {c['id']}"
    human_sleep(1.5, 2.5)
    
    desc = ""
    try:
        h1 = driver.find_element(By.XPATH, '//h1[@data-e2e="browse-video-desc"]')
        desc = h1.text
    except:
        try:
            meta = driver.find_element(By.XPATH, '//meta[@property="og:description" or @name="description"]')
            desc = meta.get_attribute("content")
        except:
            pass
            
    if not desc or "TikTok - Make Your Day" in desc:
        page_title = driver.title
        if " | " in page_title and "TikTok - Make Your Day" not in page_title:
            desc = page_title.split(" | ", 1)[1].replace("TikTok", "").strip()
            
    desc = clean_tiktok_desc(desc, c["username"])
    if not desc: 
        desc = f"TikTok Video {c['id']}"
        
    cache_set(c["id"], desc, c["username"])
    return desc

# ================================================================
#  PARALLEL DOWNLOAD PHASE (WITH FFMPEG)
# ================================================================

def download_worker(entry):
    vid_id = entry["id"]
    final_filepath = DOWNLOAD_DIR / f"{vid_id}.mp4"
    raw_filepath = DOWNLOAD_DIR / f"{vid_id}_raw.mp4"
    
    is_dup, msg = check_duplicate(vid_id)
    if is_dup:
        return {"status": "SKIPPED", "id": vid_id, "msg": msg}
    
    if final_filepath.exists():
        return {"status": "SUCCESS", "id": vid_id, "file": final_filepath, "entry": entry, "hash": "cached"}

    ydl_opts = {
        # Save as _raw.mp4 if we need to process it, otherwise save directly as .mp4
        "outtmpl": str(raw_filepath) if EVADE_CONTENT_ID else str(final_filepath),
        "format": "mp4/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "cookiesfrombrowser": ("brave",),
    }

    try:
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(entry["url"], download=False)
            
            dur = info.get("duration", 0) or 0
            if dur > MAX_DURATION_SEC:
                return {"status": "SKIPPED", "id": vid_id, "msg": f"Too long ({dur}s)"}
                
            likes = info.get("like_count") or 0
            if likes < MIN_LIKES:
                return {"status": "SKIPPED", "id": vid_id, "msg": f"Too few likes ({likes})"}
                
            thumb_url = info.get("thumbnail")
            thumb_hash = compute_thumb_hash(thumb_url)
            entry["hash"] = thumb_hash
            
            is_dup, msg = check_duplicate(vid_id, thumb_hash)
            if is_dup:
                return {"status": "SKIPPED", "id": vid_id, "msg": msg, "hash": thumb_hash}
            
            # Download the video
            ydl.download([entry["url"]])
            
            # --- FFMPEG CONTENT ID EVASION ---
            if EVADE_CONTENT_ID and raw_filepath.exists():
                logging.info(f"  [ffmpeg] Shifting speed/pitch ({SPEED_MULTIPLIER}x) for {vid_id}...")
                pts_mult = 1.0 / SPEED_MULTIPLIER
                
                # atempo speeds up audio to match the video speedup without distorting voices too much.
                # setpts adjusts the video frame timestamps so they play faster.
                cmd = [
                    FFMPEG_EXE, "-y", "-i", str(raw_filepath),
                    "-filter_complex", f"[0:v]setpts={pts_mult:.5f}*PTS,hflip[v];[0:a]atempo={SPEED_MULTIPLIER},asetrate=44100*1.03,aresample=44100[a]",
                    "-map", "[v]", "-map", "[a]",
                    "-c:v", "libx264", "-crf", "23", "-preset", "fast",
                    "-c:a", "aac", "-b:a", "128k",
                    str(final_filepath)
                ]
                
                try:
                    # Run FFmpeg silently in the background
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                    # Clean up the original unmodified file
                    raw_filepath.unlink()
                except Exception as e:
                    logging.error(f"  [ffmpeg] Failed to process {vid_id}: {e}")
                    return {"status": "ERROR", "id": vid_id, "msg": "FFmpeg processing failed"}
            
            if final_filepath.exists():
                return {"status": "SUCCESS", "id": vid_id, "file": final_filepath, "entry": entry, "hash": thumb_hash}
                
    except Exception as e:
        return {"status": "ERROR", "id": vid_id, "msg": f"Download failed: {str(e)[:50]}"}
        
    return {"status": "ERROR", "id": vid_id, "msg": "Unknown error"}

# ================================================================
#  YOUTUBE UPLOAD
# ================================================================

def upload_short(driver, filepath, title, description):
    logging.info(f"\n[youtube] uploading: {filepath.name}")
    
    # Force a hard reset to clear any stuck modals from failed retries
    driver.get("about:blank")
    try:
        WebDriverWait(driver, 1).until(EC.alert_is_present())
        driver.switch_to.alert.accept()
    except:
        pass
        
    driver.get("https://studio.youtube.com")
    human_sleep(2, 4)

    try:
        WebDriverWait(driver, 15).until(EC.element_to_be_clickable((By.CSS_SELECTOR, "#create-icon, ytcp-button#create-icon"))).click()
        human_sleep(1, 2)
        WebDriverWait(driver, 8).until(EC.element_to_be_clickable((By.XPATH, '//*[contains(text(),"Upload video")]'))).click()
    except Exception:
        driver.get("https://www.youtube.com/upload")
        
    human_sleep(2, 3)

    try:
        fi = WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.CSS_SELECTOR, 'input[type="file"]')))
        fi.send_keys(str(filepath.absolute()))
        logging.info("  file attached")
    except Exception:
        return False, "Failed to attach file"

    human_sleep(5, 7)

    # Title
    try:
        t = WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.XPATH, '//*[@id="title-textarea"]//*[@id="textbox"]')))
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", t)
        human_sleep(1, 2)
        
        # Force-inject text via JS to bypass invisible overlays intercepting clicks
        driver.execute_script("""
            arguments[0].focus();
            arguments[0].textContent = arguments[1];
            arguments[0].dispatchEvent(new Event('input', { bubbles: true }));
        """, t, title)
    except Exception as e:
        logging.warning("  WARNING - title failure")

    # Description
    try:
        d = WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.XPATH, '//*[@id="description-textarea"]//*[@id="textbox"]')))
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", d)
        human_sleep(1, 2)
        
        driver.execute_script("""
            arguments[0].focus();
            arguments[0].textContent = arguments[1];
            arguments[0].dispatchEvent(new Event('input', { bubbles: true }));
        """, d, description)
    except Exception as e:
        pass

    # Not made for kids
    try:
        kids = WebDriverWait(driver, 15).until(EC.presence_of_element_located((By.XPATH, '//tp-yt-paper-radio-button[@name="NOT_MADE_FOR_KIDS"] | //*[contains(text(), "No, it\'s not made for kids")]')))
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", kids)
        human_sleep(1, 2)
        driver.execute_script("arguments[0].click();", kids)
    except Exception as e:
        pass

    for step in ["Details", "Checks", "Visibility"]:
        try:
            btn = WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.ID, "next-button")))
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn)
            human_sleep(1, 2)
            driver.execute_script("arguments[0].click();", btn)
            human_sleep(1, 2)
        except Exception:
            pass

    # Public
    try:
        pub_rad = WebDriverWait(driver, 10).until(EC.presence_of_element_located((By.XPATH, '//tp-yt-paper-radio-button[@name="PUBLIC"]')))
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", pub_rad)
        human_sleep(1, 2)
        driver.execute_script("arguments[0].click();", pub_rad)
    except Exception:
        pass

    logging.info("  waiting for upload to finish...")
    try:
        WebDriverWait(driver, 300).until_not(EC.presence_of_element_located((By.XPATH, '//*[contains(@class,"progress-bar") and not(contains(@style,"display: none"))]')))
    except Exception:
        pass

    # Publish
    try:
        pub = WebDriverWait(driver, 30).until(EC.presence_of_element_located((By.ID, "done-button")))
        WebDriverWait(driver, 30).until(lambda d: pub.get_attribute("aria-disabled") != "true")
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", pub)
        human_sleep(1, 2)
        driver.execute_script("arguments[0].click();", pub)
        logging.info("  PUBLISHED")
        
        human_sleep(5, 8)
        try:
            close_btn = WebDriverWait(driver, 5).until(EC.element_to_be_clickable((By.XPATH, '//*[contains(@id, "close-button")]')))
            driver.execute_script("arguments[0].click();", close_btn)
        except Exception:
            pass
        return True, "Success"
    except Exception as e:
        return False, f"Publish timeout: {e}"

# ================================================================
#  MAIN LOOP
# ================================================================

def main():
    init_db()
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    report_data = []
    
    logging.info("Initializing browser...")
    driver = build_driver()
    
    try:
        # 1. Scrape Candidates (Lazy Mode) + Local Cache Check
        raw_candidates = get_local_candidates()
        
        # Pull enough candidates to ensure a buffer for language filtering drops
        if len(raw_candidates) < MAX_DOWNLOADS_PER_RUN * 2:
            for tag in SEARCH_HASHTAGS:
                if len(raw_candidates) >= MAX_DOWNLOADS_PER_RUN * 3:
                    break
                raw_candidates.extend(scrape_hashtag_with_selenium(driver, tag, VIDEOS_PER_HASHTAG, report_data))
        else:
            logging.info("\n[info] Local cache satisfied max videos per run. Skipping TikTok scrape.")
            
        # 2 & 3. Dynamic Parallel Download & Filter Phase
        logging.info(f"\n[downloads] Starting download & filter phase (Max Workers: {MAX_PARALLEL_DOWNLOADS})")
        ready_to_upload = []
        candidate_idx = 0
        
        while len(ready_to_upload) < MAX_DOWNLOADS_PER_RUN and candidate_idx < len(raw_candidates):
            batch_size = MAX_PARALLEL_DOWNLOADS * 2
            batch = raw_candidates[candidate_idx : candidate_idx + batch_size]
            candidate_idx += batch_size
            
            with ThreadPoolExecutor(max_workers=MAX_PARALLEL_DOWNLOADS) as executor:
                futures = {executor.submit(download_worker, entry): entry for entry in batch}
                
                for future in as_completed(futures):
                    if len(ready_to_upload) >= MAX_DOWNLOADS_PER_RUN:
                        executor.shutdown(cancel_futures=True)
                        break # Stop processing if we reached the quota
                        
                    res = future.result()
                    if res["status"] == "SUCCESS":
                        logging.info(f"  [✓] Downloaded/Cached/Processed: {res['id']}")
                        
                        entry = res["entry"]
                        desc = resolve_single_title(driver, entry)
                        entry["description"] = desc
                        
                        if not _is_english(desc):
                            logging.info(f"  [filter] Skipped {res['id']}: Non-English content.")
                            report_data.append({"status": "SKIPPED", "id": res["id"], "msg": "Non-English description", "hash": res.get("hash", "")})
                            try:
                                if res.get("hash") != "cached":
                                    res["file"].unlink()
                            except Exception:
                                pass
                            continue
                            
                        ready_to_upload.append(res)
                    else:
                        report_data.append(res)
                        logging.info(f"  [x] Skipped {res['id']}: {res['msg']}")

        if not ready_to_upload:
            logging.info("\nNo valid videos downloaded or passed filters. See report.")
            return

        logging.info(f"\n{len(ready_to_upload)} video(s) strictly verified and ready.")
        logging.info("Make sure you are logged into YouTube in the opened browser window.")
        input("Press Enter to begin auto-uploading to YouTube...")

        # 4. Upload Phase with Retries
        for item in ready_to_upload:
            entry = item["entry"]
            vid_id = item["id"]
            filepath = item["file"]
            thumb_hash = item.get("hash", "")
            
            final_title, final_desc = format_youtube_meta(entry["description"], entry["tag"], entry["username"])
            
            ok = False
            msg = ""
            for attempt in range(MAX_UPLOAD_RETRIES):
                ok, msg = upload_short(driver, filepath, final_title, final_desc)
                if ok:
                    break
                logging.warning(f"  Upload attempt {attempt + 1} failed: {msg}")
                if attempt < MAX_UPLOAD_RETRIES - 1:
                    human_sleep(3, 5)
            
            if ok:
                mark_uploaded(vid_id, entry["tag"], final_title, thumb_hash)
                report_data.append({"status": "SUCCESS", "id": vid_id, "msg": "Uploaded successfully", "hash": thumb_hash})
                try:
                    filepath.unlink()
                except Exception:
                    pass
            else:
                report_data.append({"status": "ERROR", "id": vid_id, "msg": f"Failed after {MAX_UPLOAD_RETRIES} attempts. Last msg: {msg}", "hash": thumb_hash})
                
    finally:
        logging.info("\nClosing browser in 5 seconds...")
        human_sleep(5, 5)
        if driver:
            driver.quit()
        
        generate_html_report(report_data)

if __name__ == "__main__":
    main()
