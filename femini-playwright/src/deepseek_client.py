import asyncio
import time
import json
import traceback
import re
from typing import Optional, Dict, Any, Tuple, List
import structlog
try:
    from patchright.async_api import BrowserContext, Page, Locator, TimeoutError as PlaywrightTimeoutError
except ImportError:
    from playwright.async_api import BrowserContext, Page, Locator, TimeoutError as PlaywrightTimeoutError
from json_repair import repair_json

from .config import Credential, Settings
from .queue_manager import Request

logger = structlog.get_logger(__name__)

class DeepSeekClient:
    """Async Playwright-based DeepSeek Chat automation client"""

    def __init__(self, context: BrowserContext, credential: Credential, settings: Settings):
        self.context = context
        self.credential = credential
        self.settings = settings
        self.page: Optional[Page] = None
        
        # State
        self.last_prompt: Optional[str] = None
        self.generation_in_progress = False
        self.force_json = False
        self.force_text = False
        self.retry = True

    async def _clean_response_text(self, text: str) -> str:
        """Clean and normalize response text"""
        if not text:
            return text

        # 1. Decode literal Unicode escapes
        if "\\u" in text or "\\U" in text:
            try:
                def decode_match(match):
                    esc = match.group(0)
                    try:
                        if esc.startswith("\\u") and len(esc) == 7:
                            return chr(int(esc[2:], 16))
                        return esc.encode('utf-8').decode('unicode-escape')
                    except Exception:
                        return esc
                
                text = re.sub(r'\\u[0-9a-fA-F]{4,5}|\\U[0-9a-fA-F]{8}', decode_match, text)
            except Exception as e:
                logger.debug("unicode_decode_failed", error=str(e))

        # 2. Remove Mojibake and problematic characters
        mojibake_chars = "âññàñññàáâãäåæçèéêëìíîïðòóôõöøùúûüýþÿâãäåæçèéêëìíîïðñòóôõöøùúûüýþÿ¦"
        table = str.maketrans('', '', mojibake_chars)
        text = text.translate(table)

        return text.strip()

    async def initialize(self):
        """Initialize the client by reusing or creating a page"""
        try:
            _ = self.context.pages
        except Exception as e:
            raise RuntimeError(f"BrowserContext is closed and cannot be reused: {e}") from e

        pages = self.context.pages
        if pages:
            self.page = pages[0]
            logger.debug("reusing_existing_page", credential_key=self.credential.key)
        else:
            self.page = await self.context.new_page()
            logger.debug("created_new_page", credential_key=self.credential.key)

    async def cleanup(self):
        """Clean up resources"""
        if self.page:
            try:
                await self.page.close()
            except Exception as e:
                logger.warning("error_closing_page", error=str(e))
            self.page = None

        logger.debug("client_cleanup_completed", credential_key=self.credential.key)

    async def navigate_to_deepseek(self):
        """Navigate to DeepSeek chat"""
        if not self.page:
            await self.initialize()

        current_url = self.page.url
        if "chat.deepseek.com" in current_url:
            logger.info("already_on_deepseek", url=current_url)
            return

        logger.info("navigating_to_deepseek", url=self.settings.deepseek_base_url)
        await self.page.goto(self.settings.deepseek_base_url, wait_until="domcontentloaded")
        await asyncio.sleep(3)
        logger.info("navigation_completed")

    async def _is_logged_in(self) -> bool:
        """Check if already logged in"""
        try:
            # Let's save the HTML to learn the exact DOM selectors for deepseek chat interface
            await asyncio.sleep(2)
            
            # Temporary loose checks, will be refined with actual DOM
            selectors = [
                "textarea",
                "[placeholder*='Message']",
                "[placeholder*='message']"
            ]
            
            for selector in selectors:
                try:
                    element = self.page.locator(selector).first
                    if await element.is_visible(timeout=2000):
                        return True
                except Exception:
                    continue

            return False
        except Exception as e:
            logger.warning("error_checking_login_status", error=str(e))
            return False

    async def click_google_signin(self):
        """Click Google sign in on the DeepSeek login page"""
        # Go to sign in page
        await self.page.goto(f"{self.settings.deepseek_base_url}/sign_in", wait_until="domcontentloaded")
        await asyncio.sleep(3)
        
        # Click Google Sign In
        selectors = [
            ".ds-sign-in-form__social-link:has-text('Log in with Google')"
        ]
        
        for selector in selectors:
            try:
                element = self.page.locator(selector).first
                if await element.is_visible(timeout=2000):
                    # Check if it opens a popup
                    try:
                        async with self.context.expect_page(timeout=5000) as page_info:
                            await element.click()
                        popup = await page_info.value
                        logger.info("google_signin_popup_opened")
                        self.page = popup # Switch context to popup
                    except Exception:
                        logger.info("clicked_google_signin_no_popup", selector=selector)
                    
                    await asyncio.sleep(2)
                    return True
            except Exception:
                continue
                
        logger.warning("google_sign_in_button_not_found")
        return False

    async def enter_email(self):
        """Enter email address in the Google login form"""
        try:
            email_input = self.page.locator("#identifierId").first
            await email_input.wait_for(state="visible", timeout=10000)
            await email_input.fill("")
            await email_input.fill(self.credential.email)
            logger.debug("email_entered")
        except Exception as e:
            logger.error("error_entering_email", error=str(e), trace=traceback.format_exc())
            raise

    async def click_next_button(self):
        """Click the Next button"""
        try:
            next_button = self.page.locator("button:has-text('Next')").first
            await next_button.wait_for(state="visible", timeout=5000)
            await next_button.click()
            logger.debug("clicked_next_button")
            await asyncio.sleep(2)
        except Exception as e:
            logger.error("error_clicking_next", error=str(e), trace=traceback.format_exc())
            raise

    async def enter_password(self):
        """Enter password in the Google login form"""
        try:
            password_input = self.page.locator("input[name='Passwd']").first
            await password_input.wait_for(state="visible", timeout=30000)
            await asyncio.sleep(3)
            await password_input.fill("")
            await password_input.fill(self.credential.password)
            logger.debug("password_entered")
        except Exception as e:
            logger.error("error_entering_password", error=str(e), trace=traceback.format_exc())
            raise
            
    async def _get_login_blocker(self) -> Optional[str]:
        """Return the current Google login blocker, if one is visible."""
        blocker_selectors = {
            "password_required": "input[name='Passwd']:visible",
            "captcha_required": "iframe[src*='recaptcha']:visible, iframe[title*='reCAPTCHA']:visible, iframe[src*='hcaptcha']:visible, iframe[title*='hCaptcha']:visible, [id*='captcha']:visible, [class*='captcha']:visible",
        }
        for blocker, selector in blocker_selectors.items():
            try:
                if await self.page.locator(selector).first.is_visible(timeout=500):
                    return blocker
            except Exception:
                pass

        try:
            url = self.page.url.lower()
            body_text = (await self.page.locator("body").inner_text(timeout=500)).lower()
            captcha_terms = ("recaptcha", "captcha", "i'm not a robot", "verify you are human")
            if "challenge" in url or any(term in body_text for term in captcha_terms):
                return "captcha_required"
        except Exception:
            pass
        return None

    async def _wait_for_captcha_resolution(self, timeout: int = 600) -> None:
        """Wait for a manually solved CAPTCHA before continuing login."""
        logger.warning("captcha_blocking_login_waiting_for_manual_resolution", timeout=timeout)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            # Revert to main page if popup was closed
            if self.page.is_closed() and self.context.pages:
                self.page = self.context.pages[0]
                
            if await self._is_logged_in():
                logger.info("logged_in_during_captcha_wait")
                return
                
            if await self._get_login_blocker() != "captcha_required":
                logger.info("captcha_resolved_continuing_login")
                return
            await asyncio.sleep(1)

        raise RuntimeError(f"CAPTCHA was not resolved within {timeout} seconds")

    async def wait_for_dashboard(self):
        """Wait for DeepSeek chat dashboard to load"""
        try:
            # Simple wait for the URL to change back to deepseek or for textarea
            for _ in range(30):
                if "deepseek.com" in self.page.url and await self._is_logged_in():
                    logger.info("dashboard_loaded")
                    return
                await asyncio.sleep(1)
                
            raise PlaywrightTimeoutError("Timeout waiting for dashboard")
        except Exception as e:
            logger.error("error_waiting_for_dashboard", error=str(e), trace=traceback.format_exc())
            raise

    async def setup(self):
        """Complete setup and login process"""
        logger.info("setup_started", credential_key=self.credential.key)

        await self.initialize()
        await self.navigate_to_deepseek()
        await asyncio.sleep(2)

        if await self._is_logged_in():
            logger.info("setup_completed_already_logged_in", credential_key=self.credential.key)
            return

        logger.info("starting_manual_login", credential_key=self.credential.key)
        
        await self.click_google_signin()
        
        # Check if already on password or if we need email
        try:
            email_input = self.page.locator("#identifierId").first
            if await email_input.is_visible(timeout=5000):
                await self.enter_email()
                await self.click_next_button()
        except Exception:
            pass

        # Google login flow
        dashboard_reached = False
        
        for _ in range(15):
            if self.page.is_closed() and self.context.pages:
                self.page = self.context.pages[0]
                
            login_blocker = await self._get_login_blocker()
            if login_blocker == "password_required":
                break
            if login_blocker == "captcha_required":
                await self._wait_for_captcha_resolution()
                continue
            if await self._is_logged_in():
                dashboard_reached = True
                break
            await asyncio.sleep(1)
            
        if not dashboard_reached:
            # We might still be waiting for password, or just slow
            if not self.page.is_closed():
                try:
                    await self.enter_password()
                    await self.click_next_button()
                except Exception:
                    pass
            
            # Handle post-password captchas or recovery
            for _ in range(15):
                if self.page.is_closed() and self.context.pages:
                    self.page = self.context.pages[0]
                    
                login_blocker = await self._get_login_blocker()
                if login_blocker == "captcha_required":
                    await self._wait_for_captcha_resolution()
                    continue

                if await self._is_logged_in():
                    break
                await asyncio.sleep(1)
                
        if self.page.is_closed() and self.context.pages:
            self.page = self.context.pages[0]
            
        await self.wait_for_dashboard()
        logger.info("setup_completed_with_manual_login", credential_key=self.credential.key)

    async def get_current_chat_id(self) -> Optional[str]:
        """Get the current chat ID from the URL."""
        current_url = self.page.url
        match = re.search(r"/a/chat/s/([a-zA-Z0-9-]+)", current_url)
        if match:
            return match.group(1)
        return None

    async def load_chat(self, chat_id: str):
        """Load a specific chat by ID."""
        current_chat_id = await self.get_current_chat_id()
        if current_chat_id != chat_id:
            chat_url = f"https://chat.deepseek.com/a/chat/s/{chat_id}"
            logger.info("loading_different_chat", from_chat=current_chat_id, to_chat=chat_id)
            await self.page.goto(chat_url)
            await self.page.wait_for_load_state("domcontentloaded")
            await self.get_editor()
        else:
            logger.info("already_in_requested_chat", chat_id=current_chat_id)

    async def get_editor(self) -> Locator:
        """Get the text editor element."""
        # Generic fallback selector for now
        selector = "textarea"
        try:
            element = self.page.locator(selector).first
            await element.wait_for(state="visible", timeout=10000)
            return element
        except Exception:
            logger.error("no_editor_found", selector=selector)
            raise RuntimeError("Could not find text editor element")

    async def _set_toggle(self, name: str, enable: bool):
        """Enable or disable a specific toggle like DeepThink or Search."""
        try:
            # The span is inside the toggle button - use :has() to match by inner span text
            btn = self.page.locator(f".ds-toggle-button:has(span:text-is('{name}'))").first
            is_pressed = await btn.get_attribute("aria-pressed", timeout=5000)
            is_enabled = is_pressed == "true"

            logger.info(
                "evaluating_toggle",
                feature=name,
                is_enabled=is_enabled,
                enable=enable,
                is_pressed=is_pressed,
            )

            if is_enabled != enable:
                logger.info("toggling_feature", feature=name, enable=enable, was_enabled=is_enabled)
                await btn.click()
                await asyncio.sleep(0.5)
        except Exception as e:
            logger.warning("failed_to_set_toggle", feature=name, error=str(e))

    async def send_prompt(self, prompt_text: str, deepthink: bool = False, search: bool = False) -> int:
        """Send a prompt to DeepSeek."""
        logger.info("send_prompt_started", prompt=prompt_text[:50] + "...", deepthink=deepthink, search=search)
        
        self.generation_in_progress = True
        self.last_prompt = prompt_text

        try:
            await self._set_toggle("DeepThink", deepthink)
            await self._set_toggle("Search", search)

            editor = await self.get_editor()
            await editor.click()

            await self.page.keyboard.press("Control+a")
            await self.page.keyboard.press("Delete")
            await asyncio.sleep(0.5)

            await editor.fill(prompt_text)
            await asyncio.sleep(0.5)

            # Get message count before sending
            old_count = await self.page.locator(".ds-markdown.ds-assistant-message-main-content").count()

            # Try to send via enter
            await editor.press("Enter")
            await asyncio.sleep(2)
            
            return old_count

        except Exception as e:
            logger.error("error_sending_prompt", error=str(e))
            self.generation_in_progress = False
            raise

    async def get_response(self, old_count: Optional[int] = None, 
                           stable_check_interval: float = 2.0, stable_cycles: int = 2,
                           force_json: bool = False, force_text: bool = False, retry_count: int = 0) -> Optional[str]:
        """Wait for and get response."""
        try:
            # DeepSeek redirects to /a/chat/s/<uuid> when a new chat starts
            await self.page.wait_for_url(re.compile(r".*/a/chat/s/.*"), timeout=10000)
        except Exception:
            pass

        timeout_seconds = self.settings.timeout
        logger.info("waiting_for_response", retry_count=retry_count, timeout=timeout_seconds)

        try:
            if old_count is None:
                old_count = await self.page.locator(".ds-markdown.ds-assistant-message-main-content").count()
            
            await asyncio.sleep(1)
            
            start_time = time.time()
            success = False
            
            while time.time() - start_time < timeout_seconds:
                current_count = await self.page.locator(".ds-markdown.ds-assistant-message-main-content").count()
                if current_count > old_count:
                    success = True
                    break
                await asyncio.sleep(1)
                
            if not success:
                raise PlaywrightTimeoutError("Timeout waiting for new message")

        except (asyncio.TimeoutError, PlaywrightTimeoutError):
            logger.warning("timeout_waiting_for_new_message")
            self.generation_in_progress = False
            return None

        # Poll until text stabilizes
        stable_count = 0
        last_text = ""
        start_time = time.time()

        while time.time() - start_time < self.settings.max_timeout:
            current_text = ""
            
            message_elements = self.page.locator(".ds-markdown.ds-assistant-message-main-content")
            count = await message_elements.count()
            
            if count > 0:
                last_message = message_elements.nth(count - 1)
                current_text = (await last_message.evaluate("el => el.innerText") or "").strip()
            
            if current_text:
                if current_text == last_text:
                    stable_count += 1
                    if stable_count >= stable_cycles:
                        self.generation_in_progress = False
                        
                        cleaned_text = await self._clean_response_text(current_text)

                        if force_json or self.force_json:
                            try:
                                repaired = repair_json(cleaned_text)
                                return repaired
                            except Exception as e:
                                logger.warning("json_repair_failed", error=str(e))
                            
                        logger.debug("response_received", length=len(cleaned_text))
                        return cleaned_text
                else:
                    stable_count = 0

                last_text = current_text
                await asyncio.sleep(stable_check_interval)
            else:
                await asyncio.sleep(stable_check_interval)

        self.generation_in_progress = False
        cleaned_text = await self._clean_response_text(last_text if last_text else "")
        return cleaned_text if cleaned_text else None

    async def process_request(self, request: Request) -> Dict[str, Any]:
        """Main entry point for request processing"""
        start_time = time.time()
        logger.info("processing_request", task_id=request.task_id)

        if request.is_image:
            logger.warning("image_submission_not_supported", task_id=request.task_id)
            return {
                "success": False,
                "error": "Image submission is not supported in DeepSeek.",
                "processing_time": time.time() - start_time
            }

        try:
            await self.setup()
            
            if request.chat_id:
                await self.load_chat(request.chat_id)
            else:
                current_chat_id = await self.get_current_chat_id()
                if current_chat_id:
                    logger.info("starting_new_chat_from_existing", current_chat=current_chat_id)
                    await self.page.goto("https://chat.deepseek.com/")
                    await self.page.wait_for_load_state("domcontentloaded")
                    await self.get_editor()
            
            old_count = await self.send_prompt(
                request.prompt,
                deepthink=request.deepthink,
                search=request.search
            )
            response_text = await self.get_response(
                old_count=old_count,
                force_json=request.force_json,
                force_text=request.force_text
            )
            
            chat_id = await self.get_current_chat_id()

            result_dict = {
                "type": "text",
                "text": response_text,
                "chat_id": chat_id,
                "success": True
            }

            if request.force_json:
                try:
                    result_dict["json"] = json.loads(response_text)
                except Exception:
                    try:
                        repaired = repair_json(response_text)
                        result_dict["json"] = json.loads(repaired)
                        if repaired != response_text:
                            result_dict["text"] = repaired
                    except Exception:
                        result_dict["json"] = None

            return {
                "success": True,
                "result": result_dict,
                "processing_time": time.time() - start_time
            }

        except Exception as e:
            logger.error("request_failed", task_id=request.task_id, error=str(e), trace=traceback.format_exc())
            return {
                "success": False,
                "error": str(e),
                "processing_time": time.time() - start_time
            }
