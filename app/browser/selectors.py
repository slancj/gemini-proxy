"""Centralized Google Search AI Mode (`udm=50`) CSS and ARIA selectors.

Keeping all volatile/obfuscated Google class names in one module makes UI
breakages easy to diagnose and patch without hunting across JS/Python files.
"""

from __future__ import annotations

# Composer / input controls
INPUT_BOX = ".ITIRGe, textarea, [role='textbox'], div[contenteditable='true']"
SEND_BUTTON = ".uMMzHc.OEueve, button[aria-label*='Send'], button[aria-label*='Submit']"
STOP_BUTTON = "button[aria-label*='Stop'], [role='button'][aria-label*='Stop']"

# Plus / model / attachment menus
PLUS_MENU_BUTTON = "button[aria-label*='dd files,'], [aria-label*='dd files,']"
ADD_FILES_ITEM = (
    "button[aria-label='Add files'], "
    "[role='menuitem'][aria-label='Add files'], "
    "[role='menuitem']:has-text('Add files')"
)
MENU_BACKDROP = "div.o8Wipc[role='presentation']"
MODEL_OPTION_TMPL = (
    "[role='menuitemradio'][aria-label='{model}'], "
    "[role='menuitemradio'][aria-label^='{model}']"
)

# Dismissible dialogs / overlays
DISMISS_BUTTONS = (
    "button[aria-label*='Close']",
    "button[aria-label*='Dismiss']",
    "button[aria-label*='Stay signed out']",
    "div[role='dialog'] button",
)

# Auth / block detection
LOGGED_IN_ACCOUNT = "a[aria-label*='Google Account:'], a[href*='SignOutOptions']"
CAPTCHA_INDICATORS = (
    "iframe[src*='recaptcha'], iframe[src*='captcha'], "
    "form#captcha-form, textarea#g-recaptcha-response"
)

# Turn / response containers
TURN_CONTAINERS = "[data-scope-id='turn']"
AIMC_CONTAINERS = "[data-subtree='aimc']"
MAIN_COL_CONTAINER = "[data-container-id='main-col']"
TARGET_ANSWER = "[data-target-container-id='5']"
SHORT_ANSWER = "[data-subtree='aimfl']"
COMPLETION_BUTTONS = (
    "button[aria-label='Copy text'], "
    "button[aria-label='Good response'], "
    "button[aria-label='Bad response']"
)

# Response HTML extraction / noise stripping
NOISE_SELECTOR = (
    "script, style, noscript, svg, button, "
    "[data-ignore-copy], [data-xid='Gd7Hsc'], [data-subtree='aimba'], "
    "[data-key='aimhl'], span.iMqumd.lrmywc, .iMHp6c, "
    "[role='dialog'], [role='alert'], [role='status'], "
    "h3.MheKwc, [data-container-id='4'], [data-container-id='rhs-col']"
)
BLOCK_SELECTOR = (
    ".ZLzG0d, .n6owBd.awi2gc, .AHmQrc, .cPGBZb.anpM1c, "
    "ul.XSq4R, ol.XSq4R, table, .rq1a2, pre"
)
CODE_WRAPPER_CLASS = "rq1a2"
CODE_LANG_SELECTOR = ".GlO4G"
