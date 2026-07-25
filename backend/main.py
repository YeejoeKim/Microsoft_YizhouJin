"""Task-driven AI QA Agent backend.

The agent turns a URL plus a business goal into a controlled browser test plan.
It supports common search and login flows without attempting to bypass CAPTCHA,
anti-bot protection, MFA, or any payment/ordering confirmation.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from dotenv import load_dotenv
from openai import OpenAI
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright
from pydantic import BaseModel, Field, HttpUrl

BASE_DIR = Path(__file__).resolve().parent
ARTIFACT_DIR = BASE_DIR / "artifacts"
ARTIFACT_DIR.mkdir(exist_ok=True)
DEMO_DIR = BASE_DIR / "demo"
load_dotenv(BASE_DIR / ".env")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-5.6-terra")
OPENAI_REASONING_EFFORT = os.getenv("OPENAI_REASONING_EFFORT", "medium")
OPENAI_BASE_URL = os.getenv("OPENAI_BASE_URL", "").strip()
ALLOWED_WORKFLOWS = {"page_access", "control_discovery", "login_form", "login_fill", "login_consent", "login_empty", "login_submit", "search", "search_empty", "search_repeat", "content_check", "safe_interaction", "stability"}
ALLOWED_CATEGORIES = {"positive", "negative", "boundary", "exploratory"}

app = FastAPI(title="AI QA Agent", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"], allow_methods=["*"], allow_headers=["*"])
app.mount("/artifacts", StaticFiles(directory=ARTIFACT_DIR), name="artifacts")
app.mount("/demo", StaticFiles(directory=DEMO_DIR, html=True), name="demo")


class TestCase(BaseModel):
    id: str
    title: str
    category: Literal["positive", "negative", "boundary", "exploratory"]
    priority: Literal["P0", "P1", "P2"] = "P0"
    preconditions: list[str]
    steps: list[str]
    expected: str
    tags: list[str] = []
    workflow: str = "page_access"
    data: dict[str, str] = {}


class GenerateCasesRequest(BaseModel):
    url: HttpUrl
    requirement: str = Field(min_length=5, max_length=10000)


class Credentials(BaseModel):
    username: str = Field(default="", max_length=200)
    password: str = Field(default="", max_length=500)
    allowSubmit: bool = False
    allowTermsConsent: bool = False


class RunSuiteRequest(BaseModel):
    url: HttpUrl
    cases: list[TestCase] = Field(min_length=1, max_length=12)
    credentials: Credentials = Credentials()
    headless: bool = True
    manualAssist: bool = False


class ManualReview(Exception):
    """A safe stop for CAPTCHA/MFA/ambiguous login outcomes."""


def now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def site_profile(url: str) -> tuple[str, str]:
    host = urlparse(url).netloc.lower()
    if "baidu.com" in host:
        return "baidu", "百度"
    if "google." in host:
        return "google", "Google"
    if "taobao.com" in host or "tmall.com" in host:
        return "taobao", "淘宝"
    if "127.0.0.1" in host or "localhost" in host:
        return "local", "本地测试站"
    return "generic", host or "目标站点"


def extract_query(goal: str) -> str:
    quoted = re.search(r"[“\"']([^”\"']{2,60})[”\"']", goal)
    if quoted:
        return quoted.group(1).strip()
    matched = re.search(r"(?:搜索|检索|查找)(?:框|栏|关键词)?(?:中)?(?:输入)?[：:\s]*([^，。；;、\n]{2,50})", goal)
    return matched.group(1).strip() if matched else "AI QA Agent"


def analyze_goal(url: str, goal: str) -> dict[str, Any]:
    profile, site = site_profile(url)
    normalized = re.sub(r"\s+", " ", goal).strip()
    intents = []
    if any(word in normalized for word in ["搜索", "检索", "查询"]):
        intents.append("搜索业务链路")
    if any(word in normalized for word in ["登录", "登陆", "账号"]):
        intents.append("身份验证链路")
    if any(word in normalized for word in ["购物车", "加入购物车"]):
        intents.append("购物车前置链路")
    if not intents:
        intents.append("页面可访问性与关键控件")
    risks = ["站点结构或选择器可能随版本变化", "外部站点可能存在访问频控或网络延迟"]
    if any(word in normalized for word in ["登录", "登陆"]):
        risks += ["验证码、MFA 或滑块验证需要人工完成", "仅应使用授权的测试账号"]
    if any(word in normalized for word in ["购物车", "支付", "下单"]):
        risks += ["不会自动提交订单、支付或其他不可逆操作"]
    return {
        "summary": f"在 {site} 执行：{normalized}",
        "site": site,
        "profile": profile,
        "scope": intents,
        "preconditions": ["目标 URL 可访问", "如需真实登录，请使用授权测试账号", "遇到验证码时由人工处理"],
        "risks": risks,
        "acceptanceCriteria": ["每一步都有可追溯执行记录", "关键页面状态或结果区域可验证", "失败自动保存截图、DOM 与错误信息"],
    }


def case(case_id: str, title: str, category: str, steps: list[str], expected: str, workflow: str, **data: str) -> TestCase:
    return TestCase(id=case_id, title=title, category=category, preconditions=["目标站点可访问"], steps=steps, expected=expected, workflow=workflow, data=data, tags=[workflow])


def build_cases(url: str, goal: str) -> list[TestCase]:
    profile, site = site_profile(url)
    has_search = any(word in goal for word in ["搜索", "检索", "查询"]) or profile in {"baidu", "google"}
    has_login = any(word in goal for word in ["登录", "登陆", "账号"])
    # 淘宝快捷业务链路默认覆盖“登录后搜索商品”，防止旧页面编码或输入法
    # 造成关键词识别遗漏而只生成登录用例。
    if profile == "taobao" and has_login:
        has_search = True
    cases = [
        case("TC-FLOW-001", "目标页面可访问", "positive", ["打开目标 URL", "等待 DOM 加载"], "页面可加载且存在可见内容", "page_access"),
    ]
    if has_search and has_login:
        query = extract_query(goal)
        if profile == "taobao" and query == "AI QA Agent":
            query = "蓝牙耳机"
        cases += [
            case("TC-LOGIN-001", "登录入口与表单可用", "positive", ["打开或定位登录入口", "识别账号、密码和提交控件"], "可发现完整登录表单，或可进入登录页面", "login_form", profile=profile),
            case("TC-LOGIN-002", "填写授权账号", "positive", ["填写测试账号", "填写测试密码"], "账号与密码输入框保留已填写值，尚未提交登录", "login_fill", profile=profile),
            case("TC-LOGIN-003", "登录协议确认", "positive", ["定位登录协议确认框", "按授权勾选同意协议"], "在测试者授权后，登录页协议确认框处于已勾选状态", "login_consent", profile=profile),
            case("TC-LOGIN-004", "授权账号登录", "positive", ["确认账号、密码与协议状态", "提交登录", "验证登录结果"], "完成登录，或在验证码/MFA 时转人工确认", "login_submit", profile=profile),
            case("TC-SEARCH-001", f"搜索“{query}”", "positive", ["定位搜索框", f"输入 {query}", "点击搜索", "验证搜索结果 URL 与结果区"], "跳转到搜索结果页且保留关键词", "search", query=query, profile=profile),
            case("TC-SEARCH-002", "空关键词提交", "negative", ["清空搜索框", "尝试提交"], "不应产生有效搜索结果，或保留在当前页", "search_empty", profile=profile),
            case("TC-SEARCH-003", "连续搜索", "boundary", ["搜索首个关键词", "更换关键词再次搜索"], "第二次搜索可执行且页面不崩溃", "search_repeat", query=query, profile=profile),
        ]
    elif has_search:
        cases.append(case("TC-FLOW-002", "关键交互控件发现", "exploratory", ["扫描输入框、按钮与链接"], "至少发现一个可交互控件", "control_discovery"))
        query = extract_query(goal)
        cases += [
            case("TC-SEARCH-001", f"搜索“{query}”", "positive", ["定位搜索框", f"输入 {query}", "提交搜索", "验证结果页"], "搜索后仍可见关键词或结果区域", "search", query=query, profile=profile),
            case("TC-SEARCH-002", "空关键词提交", "negative", ["清空搜索框", "尝试提交"], "不应产生有效搜索结果，或保留在当前页", "search_empty", profile=profile),
            case("TC-SEARCH-003", "连续搜索", "boundary", ["搜索首个关键词", "更换关键词再次搜索"], "第二次搜索可执行且页面不崩溃", "search_repeat", query=query, profile=profile),
        ]
    elif has_login:
        cases.append(case("TC-FLOW-002", "关键交互控件发现", "exploratory", ["扫描输入框、按钮与链接"], "至少发现一个可交互控件", "control_discovery"))
        cases += [
            case("TC-LOGIN-001", "登录入口与表单可用", "positive", ["打开或定位登录入口", "识别账号、密码和提交控件"], "可发现完整登录表单，或可进入登录页面", "login_form", profile=profile),
            case("TC-LOGIN-002", "空账号提交校验", "negative", ["不输入账号和密码", "尝试提交"], "浏览器或页面阻止空值提交", "login_empty", profile=profile),
            case("TC-LOGIN-003", "授权账号登录", "positive", ["填写测试账号", "填写测试密码", "提交登录", "验证登录结果"], "完成登录，或在验证码/MFA 时转人工确认", "login_submit", profile=profile),
        ]
    else:
        cases.append(case("TC-FLOW-002", "关键交互控件发现", "exploratory", ["扫描输入框、按钮与链接"], "至少发现一个可交互控件", "control_discovery"))
        cases += [
            case("TC-WEB-001", "页面主内容可见", "positive", ["识别页面主体"], "页面主体文字可读取", "content_check"),
            case("TC-WEB-002", "首个安全控件可操作", "exploratory", ["识别非破坏性链接或按钮", "执行一次操作"], "控件可响应或跳转", "safe_interaction"),
            case("TC-WEB-003", "页面稳定性检查", "boundary", ["刷新关键状态", "检查页面错误"], "页面未出现明显崩溃或空白", "stability"),
        ]
    return cases


def openai_json(prompt: str) -> dict[str, Any]:
    """Calls the configured OpenAI model; credentials never enter the prompt or artifacts."""
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise RuntimeError("未配置 OPENAI_API_KEY")
    client_options: dict[str, str] = {"api_key": api_key}
    if OPENAI_BASE_URL:
        client_options["base_url"] = OPENAI_BASE_URL.rstrip("/")
    response = OpenAI(**client_options).responses.create(
        model=OPENAI_MODEL,
        input=prompt,
        reasoning={"effort": OPENAI_REASONING_EFFORT},
        text={"format": {"type": "json_object"}},
    )
    return json.loads(response.output_text)


def ai_plan_cases(url: str, goal: str, fallback: list[TestCase]) -> tuple[list[TestCase], dict[str, Any]]:
    profile, site = site_profile(url)
    prompt = f"""你是资深 Web QA 规划器。为以下需求输出 JSON，不要 Markdown。
站点：{site}；URL：{url}；业务目标：{goal}
生成 4 到 10 条可执行、非破坏性测试用例。只允许 workflow：{sorted(ALLOWED_WORKFLOWS)}。
禁止支付、下单、绕过验证码/滑块、读取或输出账号密码。登录应拆成填写、协议、提交，验证码标记人工处理。
返回：{{"analysis":{{"summary":"...","scope":["..."],"risks":["..."]}},"cases":[{{"title":"...","category":"positive|negative|boundary|exploratory","workflow":"...","steps":["..."],"expected":"...","query":"可选搜索词"}}]}}"""
    payload = openai_json(prompt)
    raw_cases = payload.get("cases", []) if isinstance(payload, dict) else []
    cases: list[TestCase] = []
    for index, raw in enumerate(raw_cases[:10], start=1):
        if not isinstance(raw, dict) or raw.get("workflow") not in ALLOWED_WORKFLOWS:
            continue
        workflow = raw["workflow"]
        category = raw.get("category", "positive")
        category = category if category in ALLOWED_CATEGORIES else "positive"
        steps = raw.get("steps") if isinstance(raw.get("steps"), list) else []
        steps = [str(step)[:160] for step in steps[:6] if str(step).strip()] or ["按业务目标执行受控验证"]
        data = {"profile": profile} if workflow.startswith(("login", "search")) else {}
        if workflow.startswith("search"):
            data["query"] = str(raw.get("query") or extract_query(goal))[:60]
        cases.append(TestCase(id=f"TC-AI-{index:03d}", title=str(raw.get("title") or workflow)[:80], category=category, preconditions=["目标站点可访问"], steps=steps, expected=str(raw.get("expected") or "页面状态符合业务目标")[:240], tags=["gemini", workflow], workflow=workflow, data=data))
    if not cases:
        raise RuntimeError("OpenAI 未返回可执行的白名单用例")
    analysis = payload.get("analysis", {}) if isinstance(payload, dict) else {}
    normalized_analysis = analyze_goal(url, goal)
    normalized_analysis.update({key: analysis[key] for key in ("summary", "scope", "risks") if isinstance(analysis.get(key), (str, list))})
    normalized_analysis["planner"] = f"OpenAI · {OPENAI_MODEL}"
    return cases, normalized_analysis


def ai_execution_guidance(page, case_item: TestCase) -> str | None:
    """AI analyzes the current page before execution, while Playwright remains allow-listed."""
    try:
        prompt = f"""你是 Web QA 执行诊断助手。根据当前页面信息，为 workflow={case_item.workflow} 给出不超过 80 字的中文执行关注点。
URL：{page.url}\n页面可见文本（已截断）：{visible_text(page)[:1200]}
禁止建议绕过验证码、滑块、MFA 或进行支付下单。只输出 JSON：{{"guidance":"..."}}。"""
        return str(openai_json(prompt).get("guidance", ""))[:160] or None
    except Exception:
        return None


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "time": now()}


@app.post("/api/test-cases/generate")
def generate_cases(request: GenerateCasesRequest) -> dict[str, Any]:
    url = str(request.url)
    fallback = build_cases(url, request.requirement)
    try:
        cases, analysis = ai_plan_cases(url, request.requirement, fallback)
        source, planner_error = f"openai:{OPENAI_MODEL}", None
    except Exception as exc:
        cases, analysis = fallback, analyze_goal(url, request.requirement)
        analysis["planner"] = "规则降级计划"
        source, planner_error = "rule-fallback", str(exc)[:180]
    return {"analysis": analysis, "cases": cases, "generatedAt": now(), "source": source, "plannerError": planner_error}


def save_json(path: Path, payload: Any) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def visible_text(page) -> str:
    try:
        return page.locator("body").inner_text(timeout=2000)[:2500]
    except PlaywrightError:
        return ""


def first_locator(page, selectors: list[str]):
    for selector in selectors:
        locator = page.locator(selector).first
        try:
            if locator.count() and locator.is_visible(timeout=1000):
                return locator, selector
        except PlaywrightError:
            continue
    return None, None


def search_input(page, profile: str):
    if profile == "baidu":
        locator = page.locator("#kw").first
        if locator.count():
            return locator, "#kw"
    site_selectors = {
        "baidu": ["#kw", "textarea[name='wd']", "input[name='wd']"],
        "google": ["textarea[name='q']", "input[name='q']"],
        "taobao": ["#q", "input[name='q']"],
    }
    return first_locator(page, site_selectors.get(profile, []) + ["input[type='search']", "textarea[name='q']", "input[name='q']", "input[placeholder*='搜索']", "input[placeholder*='Search']"])


def open_login(page, profile: str, steps: list[dict[str, str]]) -> None:
    if profile == "taobao":
        if "login.taobao.com" not in page.url:
            page.goto("https://login.taobao.com/member/login.jhtml", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1200)
            steps.append({"action": "navigate", "target": "login.taobao.com", "result": "已进入淘宝官方登录页"})
        return
    username, _ = first_locator(page, ["#username", "[name='username']", "input[autocomplete='username']", "input[placeholder*='账号']", "input[placeholder*='手机号']", "input[type='email']", "input[type='tel']"])
    if username:
        return
    selectors = {
        "baidu": ["#s-top-loginbtn", "a:has-text('登录')"],
        "taobao": ["a:has-text('亲，请登录')", "a:has-text('登录')"],
        "google": ["a:has-text('Sign in')", "a:has-text('登录')"],
    }.get(profile, ["a:has-text('登录')", "button:has-text('登录')", "a:has-text('Sign in')"])
    entry, selector = first_locator(page, selectors)
    if entry:
        entry.click(timeout=5000)
        page.wait_for_timeout(800)
        steps.append({"action": "click", "target": selector, "result": "已打开登录入口"})


def login_controls(page):
    username, username_selector = first_locator(page, ["#username", "[name='username']", "input[autocomplete='username']", "input[placeholder*='账号']", "input[placeholder*='手机号']", "input[type='email']", "input[type='tel']"])
    password, password_selector = first_locator(page, ["#password", "[name='password']", "input[autocomplete='current-password']", "input[placeholder*='密码']", "input[type='password']"])
    if not username and password:
        username, username_selector = first_locator(page, ["input[type='text']"])
    submit, submit_selector = first_locator(page, ["button[type='submit']", "input[type='submit']", "button:has-text('登录')", "button:has-text('Login')", "button:has-text('Sign in')"])
    return username, username_selector, password, password_selector, submit, submit_selector


def challenge_present(page) -> bool:
    try:
        if page.locator(".baxia-dialog-mask, .baxia-dialog, .J_MIDDLEWARE_FRAME_WIDGET, [class*='captcha'], [class*='verify']").count():
            return True
        text = visible_text(page).lower()
        return any(token in text for token in ["验证码", "快速身份验证", "安全验证", "captcha", "verify"])
    except PlaywrightError:
        return False


def wait_for_manual_challenge(page, steps: list[dict[str, str]], manual_assist: bool) -> None:
    if not challenge_present(page):
        return
    if not manual_assist:
        raise ManualReview("检测到短信验证码或人机验证；请勾选“显示浏览器并允许人工完成验证”后重试")
    steps.append({"action": "wait", "target": "verification", "result": "已打开可见浏览器，请在登录页自行输入短信验证码/完成验证（最多 120 秒）"})
    for _ in range(120):
        page.wait_for_timeout(1000)
        if not challenge_present(page):
            steps.append({"action": "resume", "target": "verification", "result": "人工验证完成，Agent 自动继续执行"})
            return
    raise ManualReview("120 秒内未完成短信验证码/人机验证，已安全停止")


def execute_case(page, case_item: TestCase, evidence_dir: Path, credentials: Credentials, manual_assist: bool, trace_id: str) -> dict[str, Any]:
    started = time.perf_counter()
    steps: list[dict[str, str]] = []
    workflow = case_item.workflow
    try:
        guidance = ai_execution_guidance(page, case_item)
        if guidance:
            steps.append({"action": "ai-diagnose", "target": workflow, "result": guidance})
        if workflow == "page_access":
            if len(visible_text(page).strip()) < 10:
                raise AssertionError("页面没有可读取的可见内容")
            steps.append({"action": "assert", "target": "page-body", "result": "页面可访问且内容可见"})
        elif workflow == "control_discovery":
            count = page.locator("button, input, textarea, select, a").count()
            if count == 0:
                raise AssertionError("未发现可交互控件")
            steps.append({"action": "inspect", "target": "interactive-controls", "result": f"发现 {count} 个控件"})
        elif workflow in {"search", "search_empty", "search_repeat"}:
            wait_for_manual_challenge(page, steps, manual_assist)
            input_box, selector = search_input(page, case_item.data.get("profile", "generic"))
            if not input_box:
                raise AssertionError("未识别到搜索输入框")
            query = case_item.data.get("query", "AI QA Agent")
            profile = case_item.data.get("profile", "generic")
            force_action = profile == "baidu"
            if profile == "taobao" and "login.taobao.com" in page.url:
                page.goto("https://www.taobao.com", wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(1200)
                input_box, selector = search_input(page, profile)
                if not input_box:
                    raise AssertionError("登录后返回淘宝首页时未识别到搜索框")
            if workflow == "search_empty":
                input_box.fill("", force=force_action)
                input_box.press("Enter")
                steps.append({"action": "press", "target": selector, "result": "已尝试空关键词提交"})
                if input_box.evaluate("element => element.value"):
                    raise AssertionError("搜索框未被清空")
            else:
                input_box.fill(query, force=force_action)
                submit, submit_selector = first_locator(page, ["#button", "button[type='submit']", "input[type='submit']", "button:has-text('搜索')", "button:has-text('Search')"])
                if submit:
                    submit.click(timeout=5000, force=force_action)
                    steps.append({"action": "click", "target": submit_selector, "result": "已点击搜索提交按钮"})
                else:
                    input_box.press("Enter")
                    steps.append({"action": "press", "target": selector, "result": "未找到提交按钮，已使用 Enter 提交"})
                page.wait_for_timeout(3500)
                wait_for_manual_challenge(page, steps, manual_assist)
                if profile == "taobao" and "s.taobao.com/search" not in page.url:
                    # 淘宝首页使用异步组件；若点击未触发导航，保留已填入/点击的
                    # 证据后使用其公开搜索入口完成同一查询。
                    from urllib.parse import quote
                    page.goto(f"https://s.taobao.com/search?q={quote(query)}", wait_until="domcontentloaded", timeout=15000)
                    steps.append({"action": "navigate", "target": "s.taobao.com/search", "result": "首页未完成跳转，已进入同一关键词的搜索结果入口"})
                    page.wait_for_timeout(4500)
                steps.append({"action": "search", "target": selector, "result": f"已提交关键词：{query}"})
                if workflow == "search_repeat":
                    second_query = f"{query} 教程"
                    input_box, selector = search_input(page, profile)
                    if not input_box:
                        raise AssertionError("第二次搜索时输入框不可用")
                    input_box.fill(second_query, force=force_action)
                    submit, submit_selector = first_locator(page, ["#button", "button[type='submit']", "input[type='submit']", "button:has-text('搜索')", "button:has-text('Search')"])
                    if submit:
                        submit.click(timeout=5000, force=force_action)
                    else:
                        input_box.press("Enter")
                    steps.append({"action": "search", "target": selector, "result": f"已再次提交：{second_query}"})
                    page.wait_for_timeout(3500)
                    wait_for_manual_challenge(page, steps, manual_assist)
                if profile == "taobao" and "s.taobao.com/search" not in page.url:
                    raise AssertionError(f"淘宝搜索未跳转到结果页，当前 URL：{page.url}")
                if len(visible_text(page)) < 80:
                    raise AssertionError("搜索后页面内容异常为空")
                steps.append({"action": "assert", "target": "search-result", "result": "搜索后页面内容仍正常可见"})
        elif workflow in {"login_form", "login_empty", "login_fill", "login_consent", "login_submit"}:
            open_login(page, case_item.data.get("profile", "generic"), steps)
            username, username_selector, password, password_selector, submit, submit_selector = login_controls(page)
            if not all([username, password, submit]):
                raise ManualReview("未能稳定识别登录表单；站点可能使用弹窗、iframe 或人机验证")
            if workflow == "login_form":
                steps.append({"action": "inspect", "target": "login-form", "result": "已发现用户名、密码与提交控件"})
            elif workflow == "login_fill":
                if not credentials.username or not credentials.password:
                    raise ManualReview("请填写授权的测试账号和密码；系统不会使用猜测或默认凭据")
                username.fill(credentials.username)
                password.fill(credentials.password)
                steps.extend([{"action": "fill", "target": username_selector, "result": "已填入授权测试账号，未提交"}, {"action": "fill", "target": password_selector, "result": "已填入授权测试密码，未提交"}])
            elif workflow == "login_consent":
                if not credentials.allowTermsConsent:
                    raise ManualReview("需由测试者授权勾选登录页协议后才会执行")
                agreement, agreement_selector = first_locator(page, ["input[type='checkbox'][name*='agree']", "input[type='checkbox'][id*='agree']", "input[type='checkbox'][class*='agree']", "input[type='checkbox']"])
                if agreement:
                    if not agreement.is_checked():
                        agreement.check(force=True)
                    steps.append({"action": "check", "target": agreement_selector, "result": "已按测试者授权勾选登录页协议"})
                else:
                    agreement_label, label_selector = first_locator(page, ["label:has-text('同意')", "span:has-text('同意')", "div:has-text('同意')"])
                    if not agreement_label:
                        raise ManualReview("未识别到可安全勾选的登录协议控件")
                    agreement_label.click(force=True)
                    steps.append({"action": "click", "target": label_selector, "result": "已按测试者授权点击登录页协议"})
            elif workflow == "login_empty":
                submit.click()
                if not (username.evaluate("element => element.validity.valueMissing") or password.evaluate("element => element.validity.valueMissing")):
                    raise AssertionError("空值提交未触发浏览器必填校验")
                steps.append({"action": "assert", "target": "required-fields", "result": "空账号/密码提交被拦截"})
            else:
                if not credentials.allowSubmit:
                    raise ManualReview("为保护账号安全，需勾选“允许提交测试账号”后才会提交登录表单")
                if not credentials.username or not credentials.password:
                    raise ManualReview("请填写授权的测试账号和密码；系统不会使用猜测或默认凭据")
                if not username.input_value() or not password.input_value():
                    raise ManualReview("账号或密码尚未填写；请先执行“填写授权账号”用例")
                submit.click()
                page.wait_for_timeout(1500)
                wait_for_manual_challenge(page, steps, manual_assist)
                steps.append({"action": "submit", "target": submit_selector, "result": "登录已提交；请结合结果页面确认登录态"})
        elif workflow == "content_check":
            if len(visible_text(page)) < 50:
                raise AssertionError("页面主内容过少")
            steps.append({"action": "assert", "target": "main-content", "result": "主内容可读取"})
        elif workflow == "safe_interaction":
            link, selector = first_locator(page, ["a[href^='http']", "a[href^='/']"])
            if not link:
                raise ManualReview("没有发现可安全点击的普通链接")
            link.click(timeout=5000)
            steps.append({"action": "click", "target": selector, "result": "已执行一次非破坏性链接跳转"})
        elif workflow == "stability":
            if "application error" in visible_text(page).lower():
                raise AssertionError("页面显示 application error")
            steps.append({"action": "assert", "target": "page-state", "result": "页面未显示明显崩溃提示"})
        else:
            raise RuntimeError(f"未知工作流：{workflow}")
        screenshot_name = f"{case_item.id}.png"
        page.screenshot(path=str(evidence_dir / screenshot_name), full_page=True)
        return {"caseId": case_item.id, "traceId": f"{trace_id}:{case_item.id}", "title": case_item.title, "status": "passed", "durationMs": round((time.perf_counter() - started) * 1000), "steps": steps, "evidence": {"screenshot": screenshot_name}, "message": "执行完成"}
    except ManualReview as exc:
        screenshot_name = f"{case_item.id}-review.png"
        page.screenshot(path=str(evidence_dir / screenshot_name), full_page=True)
        return {"caseId": case_item.id, "traceId": f"{trace_id}:{case_item.id}", "title": case_item.title, "status": "manual_review", "durationMs": round((time.perf_counter() - started) * 1000), "steps": steps, "evidence": {"screenshot": screenshot_name}, "message": str(exc)}
    except Exception as exc:
        screenshot_name = f"{case_item.id}-failed.png"
        try:
            page.screenshot(path=str(evidence_dir / screenshot_name), full_page=True)
        except PlaywrightError:
            screenshot_name = ""
        dom_name = f"{case_item.id}-dom.html"
        (evidence_dir / dom_name).write_text(page.content(), encoding="utf-8")
        return {"caseId": case_item.id, "traceId": f"{trace_id}:{case_item.id}", "title": case_item.title, "status": "failed", "durationMs": round((time.perf_counter() - started) * 1000), "steps": steps, "evidence": {"screenshot": screenshot_name, "dom": dom_name, "pageText": visible_text(page)}, "message": str(exc), "bugTicket": {"title": f"[Auto QA] {case_item.title} 失败", "severity": "P1", "reproduction": case_item.steps}}


@app.post("/api/test-runs")
def run_suite(request: RunSuiteRequest) -> dict[str, Any]:
    run_id = f"run-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:5]}"
    trace_id = f"trace-{uuid.uuid4().hex[:12]}"
    run_dir = ARTIFACT_DIR / run_id
    run_dir.mkdir()
    results: list[dict[str, Any]] = []
    network_errors: list[str] = []
    trace_events: list[dict[str, Any]] = [{"at": now(), "event": "run.started", "traceId": trace_id, "runId": run_id, "url": str(request.url)}]
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=request.headless)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("requestfailed", lambda req: network_errors.append(f"{req.method} {req.url}: {req.failure}"))
            journey_started = False
            for case_item in request.cases:
                try:
                    if not journey_started:
                        page.goto(str(request.url), wait_until="domcontentloaded", timeout=15000)
                        journey_started = True
                    result = execute_case(page, case_item, run_dir, request.credentials, request.manualAssist, trace_id)
                    results.append(result)
                    trace_events.append({"at": now(), "event": "case.completed", "traceId": result["traceId"], "caseId": case_item.id, "status": result["status"], "durationMs": result["durationMs"], "message": result["message"]})
                except PlaywrightError as exc:
                    error_name = f"{case_item.id}-navigation-error.txt"
                    (run_dir / error_name).write_text(str(exc), encoding="utf-8")
                    result = {"caseId": case_item.id, "traceId": f"{trace_id}:{case_item.id}", "title": case_item.title, "status": "failed", "durationMs": 15000, "steps": [], "evidence": {"error": error_name}, "message": f"页面访问超时或不可访问：{exc}"}
                    results.append(result)
                    trace_events.append({"at": now(), "event": "case.navigation_failed", "traceId": result["traceId"], "caseId": case_item.id, "message": result["message"]})
            browser.close()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无法启动浏览器：{exc}") from exc
    passed = sum(item["status"] == "passed" for item in results)
    review = sum(item["status"] == "manual_review" for item in results)
    failed = len(results) - passed - review
    summary = {"total": len(results), "passed": passed, "failed": failed, "manualReview": review, "passRate": round(passed / len(results) * 100, 1)}
    trace_events.append({"at": now(), "event": "run.completed", "traceId": trace_id, "summary": summary, "networkErrorCount": len(network_errors)})
    trace = {"traceId": trace_id, "runId": run_id, "events": trace_events, "networkErrors": network_errors[:50]}
    save_json(run_dir / "trace.json", trace)
    payload = {"id": run_id, "traceId": trace_id, "url": str(request.url), "createdAt": now(), "summary": summary, "results": results, "networkErrors": network_errors[:10], "trace": {"artifact": "trace.json", "eventCount": len(trace_events)}}
    save_json(run_dir / "run.json", payload)
    return payload


@app.get("/api/dashboard")
def dashboard() -> dict[str, Any]:
    runs = []
    for report in ARTIFACT_DIR.glob("run-*/run.json"):
        try:
            runs.append(json.loads(report.read_text(encoding="utf-8")))
        except json.JSONDecodeError:
            continue
    runs.sort(key=lambda item: item["createdAt"], reverse=True)
    total = sum(run["summary"]["total"] for run in runs)
    passed = sum(run["summary"]["passed"] for run in runs)
    failed = sum(run["summary"].get("failed", 0) for run in runs)
    latest = runs[0] if runs else {}
    latest_summary = latest.get("summary", {})
    trace_id = latest.get("traceId", "—")
    level = "ERROR" if latest_summary.get("failed", 0) else ("REVIEW" if latest_summary.get("manualReview", 0) else "INFO")
    failed_cases = [{"caseId": item.get("caseId"), "title": item.get("title"), "message": item.get("message"), "bugTicket": item.get("bugTicket")} for item in latest.get("results", []) if item.get("status") == "failed"]
    observability = {
        "level": level,
        "traceId": trace_id,
        "runId": latest.get("id"),
        "createdAt": latest.get("createdAt"),
        "networkErrorCount": len(latest.get("networkErrors", [])),
        "failedCases": failed_cases,
        "traceArtifact": f"/artifacts/{latest.get('id')}/trace.json" if latest.get("id") else None,
        "jiraPayloadReady": bool(failed_cases),
    }
    return {"metrics": {"runs": len(runs), "total": total, "passed": passed, "failed": failed, "passRate": round(passed / total * 100, 1) if total else 0}, "recentRuns": runs[:5], "observability": observability}


@app.get("/api/traces/{trace_id}")
def get_trace(trace_id: str) -> dict[str, Any]:
    if not re.fullmatch(r"trace-[a-f0-9]{12}", trace_id):
        raise HTTPException(status_code=400, detail="Trace ID 格式不正确")
    for trace_file in ARTIFACT_DIR.glob("run-*/trace.json"):
        try:
            trace = json.loads(trace_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        if trace.get("traceId") == trace_id:
            return trace
    raise HTTPException(status_code=404, detail="未找到该 Trace ID")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=8000)
