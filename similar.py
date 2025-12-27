import asyncio
import base64
import json
from pathlib import Path
from urllib.parse import urljoin
from playwright.async_api import async_playwright, Browser, BrowserContext, Page

BASE_URL = "https://etenders.gov.in/"
LISTING_URL = "https://etenders.gov.in/eprocure/app?page=WebTenderStatusLists&service=page"
IMAGES_DIR = "images"

# Tender status stages in order
TENDER_STAGES = [
    ("1", "To Be Opened Tenders"),
    ("2", "Technical Bid Opening"),
    ("3", "Technical Evaluation"),
    ("4", "Financial Bid Opening"),
    ("5", "Financial Evaluation"),
    ("6", "AOC"),
    ("7", "Retender"),
    ("8", "Cancelled"),
    ("9", "Concluded")
]

# Stage extraction configuration
STAGE_HIERARCHY = {
    0: ["Basic Info"],
    1: ["Basic Info", "Bids List"],
    2: ["Basic Info", "Bids List", "Technical Evaluation"],
    3: ["Basic Info", "Bids List", "Technical Evaluation", "Financial Bid Opening"],
    4: ["Basic Info", "Bids List", "Technical Evaluation", "Financial Bid Opening", "Financial Evaluation"],
    5: ["Basic Info", "Bids List", "Technical Evaluation", "Financial Bid Opening", "Financial Evaluation", "AOC"],
    6: ["Basic Info"],
    7: ["Basic Info"],
    8: ["Basic Info", "Bids List", "Technical Evaluation", "Financial Bid Opening", "Financial Evaluation", "AOC"]
}

# ---------- Utility ----------
def ensure_image_dir(dir_path: str = IMAGES_DIR) -> Path:
    path = Path(dir_path)
    path.mkdir(parents=True, exist_ok=True)
    return path

async def create_browser_and_context(p, headless: bool = False) -> tuple[Browser, BrowserContext]:
    browser = await p.firefox.launch(headless=headless)
    context = await browser.new_context()
    return browser, context

# ---------- Captcha handling ----------
async def wait_for_captcha_and_download(page: Page, image_dir: str = IMAGES_DIR) -> Path | None:
    print("🔍 Waiting for captcha image to load...")
    try:
        await page.wait_for_selector("#captchaImage", timeout=15000)
    except:
        print("❌ Captcha element not found.")
        return None

    for attempt in range(20):
        src = await page.locator("#captchaImage").get_attribute("src")
        if src and src.startswith("data:image/png;base64,"):
            print("✅ Captcha image detected.")
            break
        await asyncio.sleep(0.2)
    else:
        print("❌ Captcha never loaded.")
        return None

    base64_data = src.split(",", 1)[1]
    image_bytes = base64.b64decode(base64_data)
    img_dir_path = ensure_image_dir(image_dir)
    file_path = img_dir_path / f"captcha_{int(asyncio.get_running_loop().time())}.png"
    file_path.write_bytes(image_bytes)
    print(f"💾 Captcha saved: {file_path}")
    return file_path

async def handle_homepage_captcha_lifecycle(page: Page, tender_status: str = "1", 
                                           wait_before_download: int = 0, 
                                           max_retries: int = 5) -> Page | None:
    for attempt in range(1, max_retries + 1):
        print(f"\n🔄 Attempt {attempt}/{max_retries}")
        print(f"⏳ Waiting {wait_before_download}s before downloading captcha...")
        await asyncio.sleep(wait_before_download)
        
        captcha_file = await wait_for_captcha_and_download(page)
        if not captcha_file:
            print("❌ Failed to download captcha, retrying...")
            await page.reload(wait_until="networkidle")
            continue

        print("\n" + "="*50)
        print(f"📷 Captcha image saved at: {captcha_file}")
        print("="*50)
        
        loop = asyncio.get_running_loop()
        captcha_value = await loop.run_in_executor(None, lambda: input("🔐 Enter the captcha value: "))

        try:
            captcha_input = page.locator("#captchaText")
            await captcha_input.fill(captcha_value.strip())
            print(f"✅ Captcha value '{captcha_value.strip()}' entered successfully!")
        except Exception as e:
            print(f"❌ Error entering captcha: {e}")
            continue

        try:
            await page.locator("#tenderStatus").select_option(tender_status)
            print(f"✅ Selected tender status: {tender_status}")
        except Exception as e:
            print(f"❌ Error selecting tender status: {e}")
            continue

        try:
            await page.locator("#Search").click()
            print("✅ Clicked Search button!")
            await page.wait_for_load_state("networkidle")

            invalid_captcha = await page.locator("span.error:has-text('Invalid Captcha')").count()
            if invalid_captcha > 0:
                print("❌ Invalid Captcha! Retrying...")
                try:
                    if captcha_file.exists():
                        captcha_file.unlink()
                except:
                    pass
                continue

            try:
                await page.wait_for_selector("table#tabList", timeout=30000)
                print("✅ Tender results table loaded!")
            except:
                print("⚠️ Tender table not found")
        except Exception as e:
            print(f"❌ Error clicking Search: {e}")
            continue

        try:
            if captcha_file.exists():
                captcha_file.unlink()
                print(f"🗑️ Deleted captcha: {captcha_file}")
        except Exception as e:
            print(f"❌ Error deleting captcha: {e}")

        return page

    print(f"❌ Failed after {max_retries} attempts")
    return None

# ---------- Listing Page ----------
async def open_listing_page(context: BrowserContext, url: str) -> Page:
    page = await context.new_page()
    print(f"🌐 Opening listing page: {url}")
    await page.goto(url, wait_until="networkidle")
    return page

async def extract_tender_links(page: Page, limit: int = 10) -> list[str]:
    anchors = await page.query_selector_all("table#tabList a[title='View Tender Status']")
    links = []
    for a in anchors[:limit]:
        href = await a.get_attribute("href")
        if href:
            links.append(urljoin(BASE_URL, href))
    print(f"🔗 Extracted {len(links)} tender links.")
    return links

# ---------- Helper to get field value ----------
async def get_field_value(page: Page, label: str) -> str | None:
    """Get value of a field by label"""
    try:
        patterns = [
            f"//td[contains(text(), '{label}')]/following-sibling::td[1]",
            f"//td[contains(., '{label}')]/following-sibling::td[1]",
            f"//td[.//text()[contains(., '{label}')]]/following-sibling::td[1]",
            f"//td[normalize-space(.)='{label}']/following-sibling::td[1]",
            f"//td[.//b[contains(text(), '{label}')]]/following-sibling::td[1]"
        ]
        
        for pattern in patterns:
            locator = page.locator(pattern).first
            if await locator.count() > 0:
                text = await locator.inner_text()
                return text.replace('\xa0', ' ').strip()
    except:
        pass
    return None

# ---------- Extract Detailed Tender Info ----------
async def extract_detailed_tender_info(page: Page) -> dict:
    """Extract detailed tender information from 'View More Details' popup"""
    print("    📋 Extracting Detailed Tender Info...")
    data = {}
    
    fields_map = {
        "tender_category": "Tender Category",
        "tender_type": "Tender Type",
        "emd_amount": "EMD Amount in ₹",
        "emd_exemption": "EMD Exemption Allowed",
        "tender_fee": "Tender Fee in ₹",
        "tender_fee_exemption": "Tender Fee Exemption Allowed",
        "work_title": "Title",
        "work_description": "Work Description",
        "tender_value": "Tender Value in ₹",
        "product_category": "Product Category",
        "bid_validity_days": "Bid Validity(Days)",
        "period_of_work_days": "Period Of Work(Days)",
        "location": "Location",
        "pincode": "Pincode",
        "bid_opening_place": "Bid Opening Place",
        "inviting_authority_name": "Name", 
        "inviting_authority_address": "Address"
    }
    
    for key, label in fields_map.items():
        value = await get_field_value(page, label)
        data[key] = value
    
    return data

# ---------- Stage Extraction Functions ----------
async def extract_basic_info(page: Page) -> dict:
    """Extract basic tender information"""
    print("    📋 Extracting Basic Info...")
    data = {}
    
    labels = {
        "organization_chain": "Organisation Chain",
        "tender_id": "Tender ID",
        "tender_ref_no": "Tender Ref No",
        "tender_reference_number": "Tender Reference Number",
        "tender_title": "Tender Title",
        "title": "Title"
    }
    
    for key, label in labels.items():
        value = await get_field_value(page, label)
        if value:
            data[key] = value
    
    return data

async def extract_bids_list(page: Page) -> dict:
    """Extract bids list section"""
    print("    📋 Extracting Bids List...")
    data = {"bids": []}
    
    try:
        table = page.locator("table#bidValidTableView")
        
        if await table.count() > 0:
            rows = await table.locator("tr").all()
            
            # Skip first 2 rows (header and column descriptions)
            for row in rows[2:]:
                cells = await row.locator("td").all()
                if len(cells) >= 5:
                    # Check if this is actually data (not header text)
                    sno_text = await cells[0].inner_text()
                    sno_text = sno_text.strip()
                    
                    # Skip if it's a header row (contains "S.No" or similar)
                    if sno_text.lower() in ['s.no', 's no', 'sno']:
                        continue
                    
                    bid = {
                        "sno": sno_text,
                        "bid_number": (await cells[1].inner_text()).strip(),
                        "bidder_name": (await cells[2].inner_text()).strip(),
                        "submitted_date": (await cells[3].inner_text()).strip(),
                        "status": (await cells[4].inner_text()).strip()
                    }
                    if len(cells) >= 6:
                        bid["remarks"] = (await cells[5].inner_text()).strip()
                    if len(cells) >= 7:
                        bid["status_updated_on"] = (await cells[6].inner_text()).strip()
                    
                    data["bids"].append(bid)
        
        data["summary"] = await get_field_value(page, "Summary")
        data["updated_by"] = await get_field_value(page, "Updated By")
        data["updated_on"] = await get_field_value(page, "Updated On")
        
    except Exception as e:
        print(f"    ⚠️ Error extracting bids: {e}")
    
    return data

async def extract_technical_evaluation(page: Page) -> dict:
    """Extract technical evaluation details"""
    print("    📋 Extracting Technical Evaluation...")
    data = {}
    
    labels = {
        "committee_chairperson": "Committee Chairperson/Co-ordinator Name",
        "committee_type": "Committee Chairperson/Co-ordinator Type",
        "committee_members": "Committee Members",
        "updated_by": "Updated By",
        "updated_on": "Updated On"
    }
    
    for key, label in labels.items():
        data[key] = await get_field_value(page, label)
    
    return data

async def extract_financial_bid_opening(page: Page) -> dict:
    """Extract financial bid opening summary only"""
    print("    📋 Extracting Financial Bid Opening Summary...")
    data = {}
    
    # Extract only summary fields from Bid Opening Summary section
    labels = {
        "type": "Type :",
        "summary": "Summary :",
        "updated_by": "Updated By :",
        "updated_on": "Updated On :"
    }
    
    for key, label in labels.items():
        value = await get_field_value(page, label)
        data[key] = value
    
    return data

async def extract_financial_evaluation(page: Page) -> dict:
    """Extract financial evaluation details"""
    print("    📋 Extracting Financial Evaluation...")
    data = {}
    
    labels = {
        "committee_chairperson": "Committee Chairperson/Co-ordinator Name",
        "committee_type": "Committee Chairperson/Co-ordinator Type",
        "committee_members": "Committee Members",
        "updated_by": "Updated By",
        "updated_on": "Updated on"
    }
    
    for key, label in labels.items():
        data[key] = await get_field_value(page, label)
    
    return data

async def extract_aoc(page: Page) -> dict:
    """Extract AOC (Award of Contract) details"""
    print("    📋 Extracting AOC...")
    data = {}
    
    labels = {
        "contract_date": "Contract Date",
        "contract_value": "Contract Value",
        "work_completion_period": "Work Completion Period in days",
        "updated_by": "Updated By",
        "updated_on": "Updated on",
        "aoc_description": "AOC Description"
    }
    
    for key, label in labels.items():
        data[key] = await get_field_value(page, label)
    
    data["awarded_bids"] = []
    try:
        table = page.locator("table#bidAocTableView")
        
        if await table.count() > 0:
            rows = await table.locator("tr").all()
            
            for row in rows[2:]:  # Skip header rows
                cells = await row.locator("td").all()
                if len(cells) >= 4:
                    bid = {
                        "sno": await cells[0].inner_text(),
                        "bid_number": await cells[1].inner_text(),
                        "bidder_name": await cells[2].inner_text(),
                        "awarded_currency": await cells[3].inner_text(),
                        "awarded_value": await cells[4].inner_text() if len(cells) > 4 else None
                    }
                    data["awarded_bids"].append(bid)
    except:
        pass
    
    return data

# ---------- Main Scraping Logic ----------
async def scrape_tender_stages(page: Page, stages_to_extract: list[str]) -> dict:
    """Scrape tender details for specified stages"""
    print(f"    🔍 Extracting stage-based data...")
    
    stages_data = {}
    
    stage_extractors = {
        "Basic Info": extract_basic_info,
        "Bids List": extract_bids_list,
        "Technical Evaluation": extract_technical_evaluation,
        "Financial Bid Opening": extract_financial_bid_opening,
        "Financial Evaluation": extract_financial_evaluation,
        "AOC": extract_aoc,
    }
    
    for stage_name in stages_to_extract:
        if stage_name in stage_extractors:
            try:
                stage_data = await stage_extractors[stage_name](page)
                stages_data[stage_name] = stage_data
                print(f"    ✅ {stage_name} extracted")
            except Exception as e:
                print(f"    ⚠️ {stage_name} failed: {e}")
                stages_data[stage_name] = None
    
    return stages_data

async def navigate_and_extract_tender(context: BrowserContext, url: str, index: int, stages_to_extract: list[str]) -> dict | None:
    """Navigate through tender pages and extract all data"""
    page = await context.new_page()
    
    try:
        print(f"\n{'='*80}")
        print(f"[Tender {index}] 🌐 Opening tender page...")
        print(f"{'='*80}")
        await page.goto(url, wait_until="domcontentloaded")
        await asyncio.sleep(2)
        
        # STEP 1: Click "View More Details" and extract detailed info
        print(f"\n[Tender {index}] 📋 STEP 1: Getting Detailed Tender Info")
        print("-" * 80)
        
        details_link = None
        selectors = [
            "a#DirectLink[title='View More Details']",
            "a[title='View More Details']",
            "//a[contains(@title, 'View More Details')]"
        ]
        
        for selector in selectors:
            link = page.locator(selector).first
            if await link.count() > 0:
                details_link = link
                break
        
        detailed_info = {}
        if details_link:
            print(f"[Tender {index}] 🖱️ Clicking 'View More Details'...")
            async with page.context.expect_page() as details_popup_info:
                await details_link.click()
            
            details_page = await details_popup_info.value
            await details_page.wait_for_load_state("domcontentloaded")
            await asyncio.sleep(1)
            
            detailed_info = await extract_detailed_tender_info(details_page)
            print(f"[Tender {index}] ✅ Detailed info extracted")
            
            await details_page.close()
        else:
            print(f"[Tender {index}] ⚠️ 'View More Details' link not found")
        
        # STEP 2: Click "View the all stage summary Details" and extract stage data
        print(f"\n[Tender {index}] 📋 STEP 2: Getting Stage Summary Data")
        print("-" * 80)
        
        summary_link = None
        summary_selectors = [
            "a#DirectLink_0[title='View the all stage summary Details']",
            "a[title='View the all stage summary Details']",
            "//a[contains(@title, 'all stage summary')]"
        ]
        
        for selector in summary_selectors:
            link = page.locator(selector).first
            if await link.count() > 0:
                summary_link = link
                break
        
        stages_data = {}
        if summary_link:
            print(f"[Tender {index}] 🖱️ Clicking 'View all stage summary Details'...")
            async with page.context.expect_page() as summary_popup_info:
                await summary_link.click()
            
            summary_page = await summary_popup_info.value
            await summary_page.wait_for_load_state("domcontentloaded")
            await asyncio.sleep(1)
            
            stages_data = await scrape_tender_stages(summary_page, stages_to_extract)
            print(f"[Tender {index}] ✅ Stage data extracted")
            
            await summary_page.close()
        else:
            print(f"[Tender {index}] ⚠️ 'View all stage summary Details' link not found")
        
        # Combine all data
        tender_data = {
            "tender_index": index,
            "detailed_tender_info": detailed_info,
            "stages": stages_data
        }
        
        return tender_data
        
    except Exception as e:
        print(f"[Tender {index}] ❌ Error: {e}")
        import traceback
        traceback.print_exc()
        return None
    finally:
        await page.close()

# ---------- Display Functions ----------
def print_tender_data(tender_data: dict):
    """Display tender data in formatted terminal output"""
    print("\n" + "="*80)
    print(f"TENDER #{tender_data['tender_index']}")
    print("="*80)
    
    # Display Detailed Tender Info
    if tender_data.get("detailed_tender_info"):
        print(f"\n📌 DETAILED TENDER INFORMATION")
        print("-" * 80)
        for key, value in tender_data["detailed_tender_info"].items():
            print(f"  {key}: {value}")
    
    # Display stage-based data
    for stage_name, stage_data in tender_data.get("stages", {}).items():
        print(f"\n📌 {stage_name.upper()}")
        print("-" * 80)
        
        if stage_data is None:
            print("  ⚠️ No data available")
            continue
        
        if isinstance(stage_data, dict):
            for key, value in stage_data.items():
                if key == "bids" and isinstance(value, list):
                    print(f"\n  {key.upper()}:")
                    for i, bid in enumerate(value, 1):
                        print(f"    Bid {i}:")
                        for k, v in bid.items():
                            print(f"      {k}: {v}")
                elif key == "awarded_bids" and isinstance(value, list):
                    print(f"\n  {key.upper()}:")
                    for i, bid in enumerate(value, 1):
                        print(f"    Award {i}:")
                        for k, v in bid.items():
                            print(f"      {k}: {v}")
                else:
                    print(f"  {key}: {value}")
    
    print("="*80)

# ---------- Main Process ----------
async def process_tenders_with_selection(n: int = 10, headless: bool = False) -> None:
    print("\n" + "="*80)
    print("SELECT TENDER STAGE TO EXTRACT DATA UP TO:")
    print("="*80)
    for i, (code, name) in enumerate(TENDER_STAGES):
        print(f"  {i+1}. {name}")
    print("="*80)
    
    loop = asyncio.get_running_loop()
    selection = await loop.run_in_executor(
        None, 
        lambda: input("\nEnter stage number (1-9): ")
    )
    
    try:
        stage_num = int(selection)
        if stage_num < 1 or stage_num > 9:
            print("❌ Invalid selection. Must be between 1-9.")
            return
        
        selected_stage_index = stage_num - 1
        tender_status_code, stage_name = TENDER_STAGES[selected_stage_index]
        stages_to_extract = STAGE_HIERARCHY.get(selected_stage_index, ["Basic Info"])
        
        print(f"\n✅ Selected: {stage_name}")
        print(f"📋 Will extract stages: {', '.join(stages_to_extract)}")
        
    except ValueError:
        print("❌ Invalid input. Please enter a number.")
        return
    
    async with async_playwright() as p:
        browser, context = await create_browser_and_context(p, headless=headless)
        try:
            listing_page = await open_listing_page(context, LISTING_URL)
            
            result_page = await handle_homepage_captcha_lifecycle(
                listing_page, 
                tender_status=tender_status_code
            )
            
            if not result_page:
                print("❌ Failed to complete captcha/search flow.")
                return
            
            tender_links = await extract_tender_links(result_page, limit=n)
            if not tender_links:
                print("❌ No tender links found.")
                return
            
            print(f"\n🚀 Processing {len(tender_links)} tenders...\n")
            
            for i, url in enumerate(tender_links, start=1):
                tender_data = await navigate_and_extract_tender(
                    context, url, i, stages_to_extract
                )
                if tender_data:
                    print_tender_data(tender_data)
                
                await asyncio.sleep(1)
            
            print(f"\n✅ Completed processing {len(tender_links)} tenders!")
            
        finally:
            await context.close()
            await browser.close()

# ---------- Entry Point ----------
if __name__ == "__main__":
    asyncio.run(process_tenders_with_selection(n=3, headless=False))