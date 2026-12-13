from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
import os
import tempfile
import time
import traceback

from chrome_manager import (
    ChromeBusyError,
    apply_low_memory_chrome_options,
    build_chrome_service,
    chrome_session_lock,
    cleanup_chrome_session,
    get_chrome_version_main,
    print_tail_of_log,
)

MAX_SURVEY_SECONDS = 120


def rubios_survey(headless=True):
    try:
        with chrome_session_lock(wait_seconds=0):
            chrome_options = webdriver.ChromeOptions()
            apply_low_memory_chrome_options(
                chrome_options,
                headless=headless,
                disable_images=True,
            )

            driver = None
            user_data_dir = tempfile.mkdtemp(prefix="rubios_chrome_")
            log_fd, log_path = tempfile.mkstemp(prefix="rubios_cd_", suffix=".log")
            os.close(log_fd)
            chrome_options.add_argument(f"--user-data-dir={user_data_dir}")

            try:
                started_at = time.monotonic()
                version_main = get_chrome_version_main(
                    getattr(chrome_options, "binary_location", None)
                )
                service = build_chrome_service(
                    version_main=version_main,
                    log_path=log_path,
                )
                driver = webdriver.Chrome(service=service, options=chrome_options)
                driver.set_page_load_timeout(30)

                def wait_for_new_url(drv, previous_url, timeout=5):
                    WebDriverWait(drv, timeout).until(
                        lambda d: d.current_url != previous_url
                    )

                driver.get("https://www.tellrubios.com/")

                current_url = driver.current_url
                wait = WebDriverWait(driver, 5)

                loop_count = 0
                while not driver.current_url.startswith("https://www.tellrubios.com/Survey.aspx"):
                    loop_count += 1
                    if loop_count > 10 or time.monotonic() - started_at > MAX_SURVEY_SECONDS:
                        return "Blocked or stuck on Rubios survey."

                    next_button = driver.find_element(by="id", value="NextButton")
                    next_button.click()
                    wait_for_new_url(driver, current_url)
                    current_url = driver.current_url

                search_text = "Validation Code: "
                page_source = driver.page_source

                loop_count = 0
                while search_text not in page_source:
                    loop_count += 1
                    if loop_count > 30 or time.monotonic() - started_at > MAX_SURVEY_SECONDS:
                        return "Blocked or stuck on Rubios survey pages."

                    driver.execute_script('''
                        var groups = {};
                        var radios = document.querySelectorAll("input[type='radio']");
                        for (var i = 0; i < radios.length; i++) {
                            var name = radios[i].name;
                            if (!groups[name]) groups[name] = [];
                            groups[name].push(radios[i]);
                        }
                        for (var name in groups) {
                            var r = groups[name][groups[name].length - 1];
                            var label = r.closest("label") || r.parentElement;
                            if (label) label.click();
                            else r.click();
                        }
                    ''')

                    wait.until(EC.visibility_of_element_located((By.ID, "NextButton")))
                    next_button = driver.find_element(by="id", value="NextButton")
                    next_button.click()
                    wait_for_new_url(driver, current_url)
                    current_url = driver.current_url
                    page_source = driver.page_source

                if driver.current_url.startswith("https://www.tellrubios.com/Finish.aspx"):
                    text_elements = driver.find_element(
                        By.XPATH, '//*[@id="finishIncentiveHolder"]/p[2]'
                    )
                    validation_code = text_elements.text.replace(search_text, "")
                    add_phrase = (
                        "Success! Online Code for a free drink or dessert with your next purchase at Rubio's:"
                    )
                    result = add_phrase + " " + validation_code
                else:
                    result = "Finished survey but couldn't find validation code."

            except Exception as e:
                traceback.print_exc()
                print_tail_of_log(log_path)
                result = f"An error occurred: {str(e)}"
            finally:
                cleanup_chrome_session(
                    driver=driver,
                    user_data_dir=user_data_dir,
                    log_path=log_path,
                )

            return result
    except ChromeBusyError as e:
        return str(e)


def main():
    valid_code = rubios_survey()
    print(valid_code)


if __name__ == "__main__":
    main()
