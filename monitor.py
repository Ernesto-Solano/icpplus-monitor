"""
monitor.py
==========

ICPPLUS appointment monitor for GitHub Actions.

Runs ONCE per execution (the GitHub Actions cron schedule calls this
repeatedly). For each client profile in data/profiles.json, it:

  1. Drives a headless Chrome browser through the ICPPLUS "Cita Previa
     Extranjeria" flow for Barcelona (province -> sin certificado ->
     procedure -> calendar).
  2. Decides whether appointment slots seem to be available.
  3. If available, sends an email with a direct link and updates
     data/status.json so the dashboard (GitHub Pages) shows an alert.

It does NOT solve CAPTCHAs and does NOT submit any booking form - that part
is always done manually by you, quickly, after the alert.

On any failure it saves a screenshot + the page HTML to data/debug/ so you
can see what the browser was actually looking at.
"""

import json
import os
import random
import re
import smtplib
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.mime.text import MIMEText

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    NoSuchElementException,
    TimeoutException,
    WebDriverException,
)


# The booking app moved from sede.administracionespublicas.gob.es (which now
# redirects to an info page with no form) to this domain. Override with the
# ICPPLUS_URL env var if it moves again.
BASE_URL = os.environ.get(
    "ICPPLUS_URL", "https://icp.administracionelectronica.gob.es/icpplus/index.html"
)

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
PROFILES_FILE = os.path.join(DATA_DIR, "profiles.json")
STATUS_FILE = os.path.join(DATA_DIR, "status.json")
DEBUG_DIR = os.path.join(DATA_DIR, "debug")

# Default selectors - the real ICPPLUS site varies slightly by province and
# changes over time. Override per-profile via "selectors" in profiles.json
# if a step gets stuck (see README).
DEFAULT_SELECTORS = {
    "cookie_accept_xpath": "//button[contains(text(),'Aceptar')]",
    "province_select_id": "form",
    "province_submit_id": "btnAceptar",
    "no_cert_link_xpath": "//a[contains(text(),'sin certificado')]",
    "tramite_select_id": "tramiteGrupo[0]",
    "tramite_submit_id": "btnEntrar",
    "intermediate_continue_xpaths": ["//input[@id='btnEntrar']"],
    "calendar_indicator_id": "calendario",
}

DEFAULT_NO_SLOTS_PHRASES = [
    "no hay citas disponibles",
    "no existen citas disponibles",
    "en este momento no hay citas disponibles",
    "no hay horas disponibles",
]

# Text that appears when the site's firewall refuses the request instead of
# serving the real page.
BLOCK_PAGE_PHRASES = [
    "the requested url was rejected",
    "please consult with your administrator",
    "your support id is",
    "request rejected",
    "access denied",
]

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587
SMTP_USER = os.environ.get("GMAIL_EMAIL", "")
SMTP_PASS = os.environ.get("GMAIL_APP_PASSWORD", "")
ALERT_TO = os.environ.get("ALERT_EMAIL_TO", "") or SMTP_USER


class BlockedError(Exception):
    """The site served a firewall/rejection page instead of the form."""


class StepError(Exception):
    """A named step of the flow failed."""


def human_delay(a: float = 0.4, b: float = 1.0) -> None:
    time.sleep(random.uniform(a, b))


def build_driver() -> webdriver.Chrome:
    options = Options()
    options.add_argument("--headless=new")
    options.add_argument("--window-size=1280,900")
    options.add_argument("--lang=es-ES")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    # "eager" = driver.get() returns once the HTML is parsed, without waiting
    # for every image/script/tracker. A single slow resource no longer hangs
    # the whole run.
    options.page_load_strategy = "eager"
    driver = webdriver.Chrome(options=options)
    driver.set_page_load_timeout(45)
    return driver


def probe_site(url: str) -> None:
    """
    Plain HTTP request (no browser) to tell apart 'site unreachable from
    this machine' from 'page loads but the browser flow is broken'.
    """
    print(f"Connectivity probe: {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read(200_000).decode("utf-8", errors="replace").lower()
            has_form = 'id="form"' in body
            print(
                f"  -> HTTP {resp.status} in {time.time() - start:.1f}s, "
                f"final URL {resp.geturl()}, {len(body)} bytes, "
                f"has province select: {has_form}"
            )
    except urllib.error.HTTPError as e:
        print(f"  -> HTTP error {e.code} in {time.time() - start:.1f}s")
    except Exception as e:
        print(f"  -> FAILED after {time.time() - start:.1f}s: {type(e).__name__}: {e}")
        print("     The site isn't answering this machine at all. That points to "
              "the network/IP (e.g. GitHub's servers), not to the script.")


def wait_and_click(driver, by, value, timeout=20):
    elem = WebDriverWait(driver, timeout).until(EC.element_to_be_clickable((by, value)))
    elem.click()
    return elem


def wait_for(driver, by, value, timeout=20):
    return WebDriverWait(driver, timeout).until(EC.presence_of_element_located((by, value)))


def page_summary(driver) -> str:
    """Short description of what the browser is showing right now."""
    try:
        title = driver.title or "(no title)"
    except WebDriverException:
        title = "(unknown)"
    try:
        url = driver.current_url
    except WebDriverException:
        url = "(unknown)"
    try:
        body = driver.find_element(By.TAG_NAME, "body").text
        body = re.sub(r"\s+", " ", body).strip()[:300]
    except (WebDriverException, NoSuchElementException):
        body = ""
    return f"title='{title}' url={url} text='{body}'"


def check_blocked(driver) -> None:
    text = driver.page_source.lower()
    for phrase in BLOCK_PAGE_PHRASES:
        if phrase in text:
            raise BlockedError(f"Firewall/rejection page detected ('{phrase}')")


def save_debug(driver, profile_id: str, log) -> None:
    if driver is None:
        return
    try:
        os.makedirs(DEBUG_DIR, exist_ok=True)
        base = os.path.join(DEBUG_DIR, profile_id)
        driver.save_screenshot(base + ".png")
        with open(base + ".html", "w", encoding="utf-8") as f:
            f.write(driver.page_source)
        log(f"Saved debug screenshot + HTML to data/debug/{profile_id}.*")
    except Exception as e:
        log(f"Could not save debug files: {e}")


def check_appointments(driver, profile: dict, log) -> tuple[bool, str]:
    """
    Run through the booking flow for a single profile and return
    (slots_available, current_url).
    """
    sel = {**DEFAULT_SELECTORS, **(profile.get("selectors") or {})}
    no_slots_phrases = profile.get("no_slots_phrases") or DEFAULT_NO_SLOTS_PHRASES

    def step(name, fn):
        try:
            return fn()
        except TimeoutException:
            check_blocked(driver)
            raise StepError(f"Timed out at step '{name}'. Page: {page_summary(driver)}")
        except NoSuchElementException as e:
            check_blocked(driver)
            raise StepError(f"Element missing at step '{name}' ({e.msg}). Page: {page_summary(driver)}")

    log("Opening ICPPLUS home page...")
    try:
        driver.get(BASE_URL)
    except TimeoutException:
        # Page never finished loading. Stop it and see whether what did load
        # is usable - the province form may already be there.
        log("Page load timed out - stopping it and checking what loaded...")
        try:
            driver.execute_script("window.stop();")
        except WebDriverException:
            pass
        if not driver.find_elements(By.ID, sel["province_select_id"]):
            raise StepError(
                f"Home page did not load within 45s and the province form is "
                f"missing. Page: {page_summary(driver)}"
            )
    human_delay(2, 4)
    check_blocked(driver)
    log(f"Loaded: {page_summary(driver)[:200]}")
    if "icpplus" not in driver.current_url:
        raise StepError(
            f"Redirected away from the booking app to {driver.current_url} - "
            f"the ICPPLUS address has probably moved again. Set ICPPLUS_URL."
        )

    # Cookie banner (optional)
    try:
        wait_and_click(driver, By.XPATH, sel["cookie_accept_xpath"], timeout=5)
        human_delay()
    except TimeoutException:
        pass

    log(f"Selecting province '{profile['province']}'...")

    def select_province():
        province_select = Select(wait_for(driver, By.ID, sel["province_select_id"]))
        province_select.select_by_visible_text(profile["province"])
        human_delay()
        wait_and_click(driver, By.ID, sel["province_submit_id"])

    step("province", select_province)
    human_delay(2, 4)
    check_blocked(driver)

    log("Choosing 'sin certificado digital'...")
    step("sin certificado", lambda: wait_and_click(driver, By.XPATH, sel["no_cert_link_xpath"]))
    human_delay(2, 4)
    check_blocked(driver)

    log(f"Selecting procedure '{profile['procedure_name']}'...")

    def select_tramite():
        tramite_select = Select(wait_for(driver, By.ID, sel["tramite_select_id"]))
        tramite_select.select_by_visible_text(profile["procedure_name"])
        human_delay()
        wait_and_click(driver, By.ID, sel["tramite_submit_id"])

    step("procedure", select_tramite)
    human_delay(2, 4)
    check_blocked(driver)

    for xpath in sel.get("intermediate_continue_xpaths", []):
        try:
            wait_and_click(driver, By.XPATH, xpath, timeout=8)
            human_delay(1, 2)
        except TimeoutException:
            continue

    check_blocked(driver)
    page_text = driver.page_source.lower()
    for phrase in no_slots_phrases:
        if phrase.lower() in page_text:
            log(f"No-slots message found ('{phrase}').")
            return False, driver.current_url

    try:
        wait_for(driver, By.ID, sel["calendar_indicator_id"], timeout=8)
        log("Calendar/slot-selection element found - slots may be available!")
        return True, driver.current_url
    except TimeoutException:
        log("No calendar element found either - assuming no slots.")
        return False, driver.current_url


def send_email(subject: str, body: str) -> None:
    if not SMTP_USER or not SMTP_PASS or not ALERT_TO:
        print("Email not configured - skipping notification.")
        return
    try:
        msg = MIMEText(body, "plain", "utf-8")
        msg["Subject"] = subject
        msg["From"] = SMTP_USER
        msg["To"] = ALERT_TO

        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=30) as server:
            server.starttls()
            server.login(SMTP_USER, SMTP_PASS)
            server.sendmail(SMTP_USER, [ALERT_TO], msg.as_string())
    except Exception as e:
        print(f"Email send error: {e}")


def load_profiles() -> list:
    with open(PROFILES_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def load_status() -> dict:
    if not os.path.exists(STATUS_FILE):
        return {"profiles": {}, "last_run": None}
    with open(STATUS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_status(status: dict) -> None:
    with open(STATUS_FILE, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=2, ensure_ascii=False)


def run_profile(profile: dict) -> dict:
    """Run one check cycle for one profile, return its status dict."""
    logs = []

    def log(msg):
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        logs.append(line)
        print(f"[{profile['name']}] {line}")

    def result(status, url=None):
        return {
            "name": profile["name"],
            "province": profile["province"],
            "procedure_name": profile["procedure_name"],
            "status": status,
            "url": url,
            "last_check": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "logs": logs[-15:],
        }

    driver = None
    try:
        driver = build_driver()
        available, url = check_appointments(driver, profile, log)
        return result("available" if available else "unavailable", url)
    except BlockedError as e:
        log(f"BLOCKED: {e}. The site is refusing requests from this machine/IP.")
        save_debug(driver, profile["id"], log)
        return result("blocked")
    except StepError as e:
        log(f"STEP FAILED: {e}")
        save_debug(driver, profile["id"], log)
        return result("error")
    except WebDriverException as e:
        # e.msg is the short message; str(e) includes the useless C++ stacktrace
        log(f"Browser/WebDriver error ({type(e).__name__}): {e.msg or 'no message'}")
        save_debug(driver, profile["id"], log)
        return result("error")
    except Exception as e:
        log(f"Unexpected error ({type(e).__name__}): {e}")
        save_debug(driver, profile["id"], log)
        return result("error")
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


def main():
    profiles = load_profiles()
    status = load_status()
    status.setdefault("profiles", {})

    if not profiles:
        print("No profiles configured in data/profiles.json - nothing to do.")
        status["last_run"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        save_status(status)
        return

    probe_site(BASE_URL)

    any_available = False

    for profile in profiles:
        if not profile.get("enabled", True):
            print(f"Skipping disabled profile: {profile['name']}")
            continue

        print(f"=== Checking profile: {profile['name']} ===")
        res = run_profile(profile)
        status["profiles"][profile["id"]] = res

        if res["status"] == "available":
            any_available = True
            subject = f"🔔 ICPPLUS slot may be available: {res['name']}"
            body = (
                f"SLOT MAY BE AVAILABLE\n\n"
                f"Client: {res['name']}\n"
                f"Province: {res['province']}\n"
                f"Procedure: {res['procedure_name']}\n\n"
                f"Link: {res['url']}\n\n"
                f"Open this link, redo province/procedure selection if "
                f"needed, use Autofill (Tampermonkey), solve CAPTCHA + SMS, "
                f"and submit FAST - slots disappear in seconds!"
            )
            send_email(subject, body)

        human_delay(1.5, 3)

    status["last_run"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    save_status(status)

    if any_available:
        print("\n*** AT LEAST ONE PROFILE HAS POSSIBLE SLOTS ***")
    else:
        print("\nNo slots found in this run.")


if __name__ == "__main__":
    main()
