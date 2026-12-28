"""상품 수집 (터미널 전용). 실행: python -m app.collect --per-category 20 --budget 4

올리브영과 다이소몰에 직접 접속하지 않습니다. Claude의 웹 검색으로 공개된 검색 결과를 읽습니다.
    1단계: 종류마다 상품 찾기 (이름, 가격, 평점). 누구나 쓰는 상품과 남성용을 따로 찾는다
    2단계: 상품마다 올해 그 판매처에서 판 근거(날짜가 적힌 행사, 순위, 리뷰, 기사)를 찾기. 없으면 지운다
           검색 결과에는 몇 년 전에 판매가 끝난 상품의 페이지도 남아 있기 때문이다
    3단계: 상품마다 공식 사이트에서 상세 정보 찾기 (피부 타입, 특징, 성분, 사용법)
           가격이나 평점이 빠졌으면 판매처에서 한 번 더 찾기
요금은 .env의 ANTHROPIC_API_KEY로 나옵니다. 중간에 멈춰도 다시 실행하면 이어서 합니다.
"""

import argparse
import json
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import anthropic
from dotenv import load_dotenv

from app.ingredients import find_ingredients
from app.products import DETAIL_FIELDS, SHOP_FIELDS, SHOPS, Fact, Product
from app.products import confirm_on_sale, delete_product, load_products, save_facts, save_product, shop_page

MODEL = "claude-haiku-5-5"
# 달러. 입력과 출력은 100만 토큰, 검색은 1번 기준입니다.
INPUT_PRICE, OUTPUT_PRICE, SEARCH_PRICE = 0.10, 0.50, 0.01
MAX_CALL_COST = 0.05  # 한 번 부를 때 넉넉히 잡은 금액. 부르기 전에 이만큼 떼어 둡니다.
MAX_PRICE_COST = 0.02  # 가격 찾기는 검색을 한 번만 하므로 적게 듭니다(보통 0.011달러).
WORKERS = 16
MAKEUP = re.compile(r"(?<![a-z])(?:BB|CC)(?![a-z])|비비\s?크림|씨씨\s?크림|쿠션|파운데이션|컨실러|커버\s?(?:크림|로션)|아이볼", re.IGNORECASE)
SEARCH_TOOL = {
    "type": "web_search_20260318", "name": "web_search",
    # 코드로 결과를 거르는 기능을 끕니다. 켜 두면 검색이 입력 오류로 실패할 때가 있었습니다.
    "allowed_callers": ["direct"],
}

CATEGORIES = {
    "올인원": ["남성 올인원 로션", "남자 올인원 에센스 옴므", "포맨 올인원 젤", "남성 올인원 크림", "옴므 올인원 플루이드",
            "지성 피부 남성 올인원", "민감성 피부 남성 올인원"],
    "스킨": ["남성 스킨", "남자 토너", "애프터쉐이브 스킨", "옴므 스킨 토너", "포맨 토너", "면도 후 진정 스킨"],
    "크림": ["민감성 피부 수분크림", "건성 피부 보습 크림", "지성 피부 수분 젤크림", "장벽 세라마이드 크림",
           "탄력 주름개선 크림", "시카 진정 크림", "판테놀 크림", "재생 크림 저자극", "히알루론산 수분크림"],
    "세럼": ["비타민C 잡티 세럼", "히알루론산 수분 세럼", "나이아신아마이드 세럼", "레티놀 주름 세럼",
           "진정 앰플", "모공 피지 세럼"],
    "토너패드": ["진정 토너패드", "각질 모공 토너패드", "수분 토너패드", "비타민 잡티 토너패드",
             "민감성 저자극 패드", "티트리 여드름 패드", "어성초 패드", "PHA 패드"],
    "클렌징": ["약산성 클렌징폼", "민감성 클렌징폼", "클렌징오일", "클렌징밤", "클렌징워터", "여드름성 피부 클렌저"],
    "선크림": ["민감성 무기자차 선크림", "지성 피부 선크림", "건성 촉촉한 선크림", "선세럼", "톤업 선크림", "선스틱"],
}

# 누구나 쓰는 상품이 이미 가득 찬 종류에서, 남성용이라고 적힌 상품을 따로 더 찾습니다.
MEN = {
    "크림": ["포맨 수분 크림", "남성 로션", "옴므 크림"],
    "클렌징": ["포맨 클렌징폼", "남성 쉐이빙 클렌징폼", "옴므 폼클렌저"],
    "선크림": ["남성 선크림 포맨", "맨 선스크린", "옴므 선크림"],  # 남성용이 거의 없습니다. 세럼은 찾지 못해 뺐습니다.
}

# 다이소몰에서는 남성 스킨케어만 조금 모읍니다.
DAISO = {
    "올인원": ["남성 올인원 로션", "옴므 올인원 플루이드", "남성스킨케어 올인원 젤로션"],
    "스킨": ["남성 스킨 토너", "포맨 토너", "애프터쉐이브 스킨"],
    "크림": ["남성 로션", "옴므 수분 크림", "포맨 크림"],
    "세럼": ["남성 에센스", "옴므 세럼 앰플"],
    "클렌징": ["남성 클렌징폼", "옴므 폼클렌징", "포맨 쉐이빙 클렌징폼"],
    "선크림": ["남성 선크림", "옴므 선크림", "포맨 선스틱"],
}

FIND_PRODUCTS = """웹 검색으로 {shop}의 "{query}" 상품을 찾으세요. 검색은 한 번이면 충분합니다.
얼굴에 쓰는 "{category}" 종류만, 서로 다른 상품으로 10개까지 고르세요. 기획전이나 검색 페이지는 빼세요.
행사 기간이나 순위에 {year}년이 적힌 상품을 먼저 고르고, 지난 연도의 날짜만 있는 상품은 빼세요.
검색 결과에 실제로 적힌 값만 쓰고, 없으면 null로 두세요. 추측하지 마세요.
price는 지금 파는 값(할인가), list_price는 할인 전 정가입니다. 어느 쪽인지 모르면 price에만 쓰세요.
마지막에 JSON 배열 하나만 출력하세요:
[{{"goods_no": "상품 주소에 적힌 상품 번호", "brand": "만든 브랜드. 판매처 이름은 아님", "name": "용량과 [광고 문구]를 뺀 상품명", "size": "",
"price": 숫자, "list_price": 숫자, "rating": 숫자, "review_count": 숫자}}]"""

FIND_DETAILS = """화장품 "{brand} {name}"({category})의 상세 정보를 웹 검색으로 찾으세요.
브랜드 공식 사이트를 먼저 찾고, 없으면 판매처를 쓰세요. 이름이 비슷한 다른 제품과 헷갈리지 마세요.
검색 결과에 실제로 적힌 내용만 쓰고, 없으면 null로 두세요. 추측하지 마세요.
마지막에 JSON 하나만 출력하세요. 네 항목은 각각 {{"value": "짧은 한국어", "url": "출처", "official": 공식 사이트면 true}} 또는 null입니다.
{{"skin_type": 맞는 피부 타입, "features": 특징, "ingredients": 들어 있는 성분 이름을 쉼표로 15개까지,
"how_to_use": 사용법}}
skin_type은 판매 설명에 적힌 것만 쓰고, 고객 리뷰에서 짐작하지 마세요.
ingredients는 제품이 내세우는 성분과 효과가 있는 성분부터 쓰세요. 향료, 변성알코올, 자외선 차단 성분이 있으면 꼭 넣으세요.
정제수, 용제, 점도 조절제 같은 바탕 성분은 빼고, '무첨가'라고 적힌 성분도 넣지 마세요."""

FIND_PRICE = """웹 검색으로 {shop}의 "{brand} {name}"(상품 번호 {goods_no})을 한 번만 검색하세요.
검색 결과에 실제로 적힌 값만 쓰고, 없으면 null로 두세요. 추측하거나 다른 상품의 값을 쓰지 마세요.
지난 연도의 행사 기간만 적힌 페이지는 예전 가격이므로 쓰지 마세요.
price는 지금 파는 값(할인가), list_price는 할인 전 정가입니다. 어느 쪽인지 모르면 price에만 쓰세요.
설명 없이 JSON 배열 하나만 출력하세요:
[{{"goods_no": "상품 주소에 적힌 상품 번호", "brand": "{brand}", "name": "{name}",
"price": 숫자, "list_price": 숫자, "rating": 숫자, "review_count": 숫자}}]"""


RANKING = "beauticslab.com"  # 올리브영 주별, 월별 순위를 날짜와 함께 모아 두는 곳
RANKED = ["맨즈케어 스킨케어", "맨즈케어 올인원 로션", "맨즈케어 클렌징", "맨즈케어 선크림", "스킨 토너", "크림", "에센스 세럼 앰플",
          "토너패드", "클렌징폼 젤", "클렌징 오일 밤", "선크림", "선세럼 선스틱"]
FIND_RANKED = """웹 검색으로 {year}년 올리브영 "{query}" 베스트 순위를 찾으세요. 가장 최근 달의 순위를 먼저 쓰세요.
{year}년이라고 적힌 순위에 실제로 있는 상품만 40개까지 옮기세요. 얼굴에 바르거나 얼굴을 씻는 상품만 고르고, 남성용을 먼저 쓰세요.
category는 다음 중 하나입니다: {categories}. 토너와 애프터셰이브는 스킨, 로션은 크림, 에센스와 앰플은 세럼, 스킨과 로션을 한 번에 끝내는 것은 올인원입니다.
마스크팩, 면도기, 색조, 여러 상품을 묶은 세트처럼 맞는 종류가 없으면 빼세요.
마지막에 JSON 배열 하나만 출력하세요: [{{"category": "", "brand": "", "name": "용량과 [광고 문구]를 뺀 상품명"}}]"""

FIND_ON_SALE = """화장품 "{brand} {name}"({category})을 {shop}에서 {year}년에도 팔았는지 웹 검색으로 확인하세요.
먼저 "{shop} {brand} {name} {year}"로 찾고, {shop} 상품 페이지가 나오지 않았으면 한 번 더 찾으세요.
이름이 비슷한 다른 제품과 헷갈리지 마세요. 용량이나 기획 세트만 다른 것은 같은 상품입니다.
근거는 검색 결과에 {year}년 날짜가 실제로 적힌 것만 됩니다: {shop} 페이지의 행사 기간("26.11.29 ~"), {shop} 월별이나 주별 순위,
{shop}에서 샀다는 리뷰, {shop} 출시나 행사를 알리는 기사. 연도가 없는 날짜는 근거가 아닙니다. 짐작하지 마세요.
화면에는 {year}년 날짜가 있어도 글의 내용이 지난 연도의 소식이면 근거가 아닙니다. 이 상품이 든 제품 라인 전체를 지금 판다는 기사는 근거가 됩니다.
마지막에 JSON 하나만 출력하세요. 없는 값은 null입니다.
{{"proof": 근거가 된 날짜와 글을 그대로, "date": "가장 최근 근거의 날짜 YYYY-MM", "url": "그 근거의 주소",
"ended": 이 상품 자체가 단종됐다고 적혀 있으면 true. 기획 세트나 행사만 끝난 것은 false,
"page": "이 상품의 {shop} 상품 페이지 주소. {year}년 날짜가 적힌 것을 먼저 고르세요", "page_dated": 그 페이지에 {year}년 날짜가 있으면 true,
"price_url": "가격을 읽은 주소. {year}년 날짜가 있는 곳만", "price": 지금 파는 값, "list_price": 할인 전 정가,
"rating": 숫자, "review_count": 숫자, "size": "용량"}}"""


class BudgetExceeded(Exception):
    pass


class Researcher:
    """Claude에게 웹 검색을 시키고, 쓴 돈을 셉니다. 한도를 넘으면 더 부르지 않습니다."""

    def __init__(self, client: anthropic.Anthropic, budget: float):
        self.client = client
        self.budget = budget
        self.spent = 0.0
        self.input_tokens = self.output_tokens = 0
        self.reserved = 0.0  # 지금 돌고 있는 요청들이 쓸 돈
        self.changed = threading.Condition()  # 위의 숫자들을 지키는 잠금

    def find_price(self, product: Product) -> Product | None:
        """판매처의 검색 결과에서 이 상품의 가격과 평점을 찾습니다.

        적힌 숫자를 옮기기만 하면 되므로 추론을 끄고 검색도 한 번만 합니다(약 7초 -> 2초).
        지시만으로는 검색을 건너뛸 때가 있어 tool_choice로 반드시 검색하게 합니다.
        """
        response = self.call(
            MAX_PRICE_COST,
            model=MODEL,
            max_tokens=4000,
            thinking={"type": "disabled"},
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": FIND_PRICE.format(
                shop=product.shop, brand=product.brand, name=product.name, goods_no=product.goods_no
            )}],
            tools=[{**SEARCH_TOOL, "max_uses": 1, "allowed_domains": [SHOPS[product.shop].domain]}],
            tool_choice={"type": "tool", "name": SEARCH_TOOL["name"]},
        )
        if response.stop_reason != "end_turn":
            return None
        found = to_products(parse_json(answer_text(response)), product.category, result_urls(response.content), product.shop)
        return next((p for p in found if p.goods_no == product.goods_no), None)

    def ask(self, prompt: str, **search_options) -> tuple[object, set[str]]:
        """(답변의 JSON, 검색 결과에 실제로 나온 주소들). JSON이 없으면 None."""
        question = {"role": "user", "content": prompt}
        messages, urls = [question], set()
        for _ in range(3):
            response = self.call(
                model=MODEL,
                max_tokens=16000,
                output_config={"effort": "low"},
                messages=messages,
                tools=[{**SEARCH_TOOL, "max_uses": 3, **search_options}],
            )
            urls |= result_urls(response.content)
            if response.stop_reason != "pause_turn":
                break
            messages = [question, {"role": "assistant", "content": response.content}]
        if response.stop_reason != "end_turn":
            return None, urls
        return parse_json(answer_text(response)), urls

    def call(self, max_cost: float = MAX_CALL_COST, **request):
        """max_cost만큼 떼어 두고 부릅니다. 동시에 도는 요청까지 합쳐도 한도 안일 때만 부릅니다. 남이 떼어 둔 돈 때문에 모자라면 끝나기를 기다립니다."""
        with self.changed:
            while self.spent + self.reserved + max_cost > self.budget:
                if not self.reserved:  # 기다려도 돌아올 돈이 없습니다.
                    raise BudgetExceeded
                self.changed.wait()
            self.reserved += max_cost
        response = None
        try:
            response = self.client.messages.create(**request)
            return response
        finally:
            with self.changed:
                self.reserved = max(0.0, round(self.reserved - max_cost, 6))  # 소수 오차가 남으면 끝없이 기다립니다.
                if response:
                    self.spent += call_cost(response.usage)
                    self.input_tokens += response.usage.input_tokens
                    self.output_tokens += response.usage.output_tokens
                self.changed.notify_all()


def call_cost(usage) -> float:
    searches = usage.server_tool_use.web_search_requests if usage.server_tool_use else 0
    tokens = usage.input_tokens * INPUT_PRICE + usage.output_tokens * OUTPUT_PRICE
    return tokens / 1_000_000 + searches * SEARCH_PRICE


def answer_text(response) -> str:
    return "".join(b.text for b in response.content if b.type == "text")


def result_urls(content) -> set[str]:
    return {
        result.url
        for block in content
        if block.type == "web_search_tool_result" and isinstance(block.content, list)
        for result in block.content
    }


def parse_json(text: str) -> object:
    """글 속의 JSON 하나를 꺼냅니다. 설명이 앞뒤에 붙어 있어도 됩니다."""
    fenced = re.findall(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    for part in [*reversed(fenced), *re.findall(r"\[.*\]|\{.*\}", text, re.DOTALL)]:
        try:
            return json.loads(part)
        except json.JSONDecodeError:
            continue
    return None


def clean_name(brand: str, name: str) -> str:
    """브랜드, 용량, 기획 세트 표시를 뺀 상품 이름."""
    name = re.sub(r"\[.*?\]|\(.*?\)|_.*$", " ", name)  # 다이소몰은 '히카페인 올인원 150 g_아모레퍼시픽'처럼 제조사를 붙입니다.
    name = re.sub(r"\d+(?:\.\d+)?\s*(?:ml|g|매|입|개|ea)\b|\d+\s*\+\s*\d+", " ", name, flags=re.IGNORECASE)
    name = re.sub(r"더블|기획/단품|기획|세트|단품|증정|증량|한정|어워즈|본품|리필|대용량", " ", name)
    spaced = r"\s*".join(re.escape(letter) for letter in "".join(brand.split()))  # '아이디얼포맨' = '아이디얼 포맨'
    name = re.sub(rf"^\s*{spaced}(?=\s)", " ", name)
    return re.sub(r"\s+", " ", name).strip(" /+")


def same_product_key(brand: str, name: str) -> str:
    """기획 세트나 용량만 다른 상품을 하나로 봅니다."""
    return re.sub(r"\W", "", brand + clean_name(brand, name)).lower()


def number(value: object, low: float, high: float) -> str | None:
    """숫자이고 말이 되는 범위일 때만 씁니다."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= value <= high:
        return None
    return f"{value:g}" if value < 1000 else str(int(value))


def to_products(rows: object, category: str, urls: set[str], shop: str = "올리브영") -> list[Product]:
    """검색 결과에 실제로 있는 상품 번호만 받아들입니다."""
    real = {goods_no for url in urls for seller, goods_no in [shop_page(url)] if seller == shop and goods_no}
    products = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("goods_no") not in real:
            continue
        if not (row.get("name") and row.get("brand")):
            continue
        brand = str(row["brand"]).split("_")[0].strip()
        name = clean_name(brand, str(row["name"]))
        if not name or re.search(r"택\s*\d", name):  # '3종 중 택 1'은 어느 상품인지 정할 수 없습니다.
            continue
        if MAKEUP.search(name) or (category != "선크림" and re.search(r"선\s?(?:크림|스틱|세럼)|선스크린", name)):
            continue  # 색조이거나, 다른 종류로 잘못 찾은 선크림
        product = Product(row["goods_no"], category, brand, name, shop=shop)
        values = {
            "price": number(row.get("price"), 500, 1_000_000),
            "list_price": number(row.get("list_price"), 500, 1_000_000),
            "rating": number(row.get("rating"), 1, 5),
            "review_count": number(row.get("review_count"), 1, 10_000_000),
            "size": str(row["size"]).strip() if row.get("size") else None,
        }
        product.facts.update({k: Fact(v, product.url) for k, v in values.items() if v})
        products.append(product)
    return products


def to_facts(row: object, urls: set[str]) -> dict[str, Fact]:
    """출처가 실제 검색 결과에 있는 값만 받아들입니다."""
    facts = {}
    for name in DETAIL_FIELDS:
        item = row.get(name) if isinstance(row, dict) else None
        if isinstance(item, dict) and item.get("value") and item.get("url") in urls:
            sold_at = shop_page(item["url"])[0] is not None  # 판매처는 공식 사이트가 아닙니다.
            facts[name] = Fact(str(item["value"]).strip(), item["url"], item.get("official") is True and not sold_at)
    return facts


def to_on_sale(row: object, urls: set[str], year: int, product: Product) -> tuple[str, dict[str, Fact]] | None:
    """(상품 번호, 확인한 값). 올해 판 근거가 없으면 None. 주소는 검색 결과에 실제로 나온 것만 받아들입니다."""
    if not isinstance(row, dict) or row.get("ended") or row.get("url") not in urls:
        return None
    month = re.match(rf"{year}-(?:0[1-9]|1[0-2])", str(row.get("date")))
    years = re.findall(r"(?<!\d)20\d\d(?!\d)", str(row.get("proof") or ""))
    if not month or not row.get("proof") or (years and str(year) not in years):
        return None
    shop, number_seen = shop_page(row["url"])
    if shop not in (None, product.shop):
        return None  # 다른 판매처에서 판 것은 근거가 아닙니다.
    goods_no = product.goods_no
    if product.shop == "올리브영":
        # 기획 세트가 바뀔 때마다 번호가 새로 생깁니다. 날짜가 적힌 페이지나 더 나중에 생긴 번호로 바꿉니다.
        page_shop, page = shop_page(row["page"]) if row.get("page") in urls else (None, None)
        if page and page_shop == product.shop:
            goods_no = page if row.get("page_dated") is True else max(page, goods_no)
    elif number_seen not in (None, goods_no):
        return None  # 다른 상품의 페이지
    facts = {"on_sale": Fact(month[0], row["url"])}
    # 순위나 기사에 적힌 가격은 쓰지만, 다른 상품이나 다른 판매처의 상품 페이지에 적힌 가격은 쓰지 않습니다.
    if row.get("price_url") in urls and shop_page(row["price_url"]) in ((None, None), (product.shop, None), (product.shop, goods_no)):
        values = {
            "price": number(row.get("price"), 500, 1_000_000), "list_price": number(row.get("list_price"), 500, 1_000_000),
            "rating": number(row.get("rating"), 1, 5), "review_count": number(row.get("review_count"), 1, 10_000_000),
            "size": str(row["size"]).strip() if row.get("size") else None,
        }
        facts.update({k: Fact(v, row["price_url"]) for k, v in values.items() if v})
    return goods_no, facts


def check_on_sale(researcher: Researcher, year: int, limit: int | None = None) -> None:
    """최근에 판 근거가 없는 상품을 확인해, 올해 판 근거를 못 찾으면 지웁니다. 검색이 실패한 상품은 남겨 두고 다음 실행 때 다시 확인합니다."""

    def check(product: Product) -> None:
        # 기사와 리뷰는 '다이소몰'보다 '다이소'라고 쓸 때가 많아, 못 찾으면 한 번 더 찾습니다.
        for shop in ("다이소몰", "다이소") if product.shop == "다이소몰" else (product.shop,):
            prompt = FIND_ON_SALE.format(shop=shop, brand=product.brand, name=product.name, category=product.category, year=year)
            found = attempt(product.name, lambda: researcher.ask(prompt))
            if not found or not found[1] or found[0] is None:
                return
            confirmed = to_on_sale(*found, year, product)
            if confirmed:
                return confirm_on_sale(product, *confirmed)
        print(f"뺌: {product.brand} {product.name}")
        delete_product(product.goods_no)

    products = [p for p in load_products() if not p.sold_recently][:limit]
    with ThreadPoolExecutor(WORKERS) as pool:
        list(pool.map(check, products))


def find_products(
    researcher: Researcher, per_category: int, year: int, men: bool = False, shop: str = "올리브영"
) -> None:
    """men이면 남성용이라고 적힌 상품만 세고, 그런 상품만 저장합니다."""
    wanted = DAISO if shop == "다이소몰" else MEN if men else CATEGORIES
    saved = load_products()
    seen = {same_product_key(p.brand, p.name) for p in saved if p.shop == shop}  # 같은 상품을 두 곳에서 팔 수 있습니다.
    counts = {c: sum(p.shop == shop and p.category == c and (p.for_men or not men) for p in saved) for c in wanted}
    jobs = [(c, q) for c, queries in wanted.items() if counts[c] < per_category for q in queries]

    def search(job):
        category, query = job
        prompt = FIND_PRODUCTS.format(shop=shop, query=query, category=category, year=year)
        found = attempt(query, lambda: researcher.ask(prompt, allowed_domains=[SHOPS[shop].domain]))
        products = to_products(found[0], category, found[1], shop) if found else []
        return sorted(products, key=lambda p: not p.for_men) if shop == "다이소몰" else products

    with ThreadPoolExecutor(WORKERS) as pool:
        results = list(pool.map(search, jobs))
    # 질문마다 돌아가며 하나씩 골라, 한 가지 피부 고민으로 쏠리지 않게 합니다.
    for rank in range(10):
        for products in results:
            if rank >= len(products):
                continue
            product = products[rank]
            key = same_product_key(product.brand, product.name)
            if men and not product.for_men:
                continue
            if key in seen or counts[product.category] >= per_category:
                continue
            seen.add(key)
            counts[product.category] += 1
            save_product(product)


def find_ranked(researcher: Researcher, per_category: int, men: int, year: int) -> None:
    """올해 순위에 오른 이름을 먼저 모으고, 하나씩 판매 근거와 상품 번호를 찾습니다. 검색 결과에 남은 옛 상품을 피할 수 있습니다."""

    def names(query: str) -> list[Product]:
        prompt = FIND_RANKED.format(query=query, year=year, categories=", ".join(CATEGORIES))
        rows = (attempt(query, lambda: researcher.ask(prompt, allowed_domains=[RANKING])) or [None])[0]
        return [
            Product("", r["category"], str(r["brand"]).strip(), clean_name(str(r["brand"]).strip(), str(r["name"])))
            for r in (rows if isinstance(rows, list) else [])
            if isinstance(r, dict) and r.get("category") in CATEGORIES and r.get("brand") and r.get("name")
            and not MAKEUP.search(str(r["name"])) and not re.search(r"\d\s*종|골라\s*담기", str(r["name"]))
        ]

    def confirm(product: Product) -> None:
        prompt = FIND_ON_SALE.format(shop=product.shop, brand=product.brand, name=product.name, category=product.category, year=year)
        found = attempt(product.name, lambda: researcher.ask(prompt))
        confirmed = found and to_on_sale(*found, year, product)
        if confirmed and confirmed[0]:  # 상품 번호를 모르면 올리브영으로 연결할 수 없습니다.
            save_product(Product(confirmed[0], product.category, product.brand, product.name, confirmed[1]))

    saved = load_products()
    seen = {same_product_key(p.brand, p.name) for p in saved if p.shop == "올리브영"}
    room = {c: per_category - sum(p.shop == "올리브영" and p.category == c for p in saved) for c in CATEGORIES}
    room_men = {c: men - sum(p.shop == "올리브영" and p.category == c and p.for_men for p in saved) for c in CATEGORIES}
    chosen = []
    with ThreadPoolExecutor(WORKERS) as pool:
        for product in [p for found in pool.map(names, RANKED) for p in found]:
            key, left = same_product_key(product.brand, product.name), room_men if product.for_men else room
            if key not in seen and left[product.category] > 0:
                seen.add(key)
                left[product.category] -= 1
                chosen.append(product)
        list(pool.map(confirm, chosen))


def find_details(researcher: Researcher, limit: int | None = None) -> None:
    def research(product: Product) -> None:
        names = {"brand": product.brand, "name": product.name}
        prompt = FIND_DETAILS.format(**names, category=product.category)
        # 다이소몰에서만 파는 상품은 다른 곳에 설명이 거의 없어, 판매 페이지도 봅니다.
        blocked = {} if product.shop == "다이소몰" else {"blocked_domains": [SHOPS[product.shop].domain]}
        found = attempt(product.name, lambda: researcher.ask(prompt, **blocked))
        if found and found[1]:  # 검색 자체가 실패했으면 다음 실행 때 다시 조사합니다.
            save_facts(product.goods_no, to_facts(*found), detailed=True)

    def recheck_price(product: Product) -> None:
        found = attempt(product.name, lambda: researcher.find_price(product))
        if found:
            save_facts(product.goods_no, {k: f for k, f in found.facts.items() if k not in product.facts})

    products = load_products(only_undetailed=True)[:limit]
    with ThreadPoolExecutor(WORKERS) as pool:
        jobs = [pool.submit(research, p) for p in products]
        jobs += [
            pool.submit(recheck_price, p) for p in products if not {"price", "rating"} <= p.facts.keys()
        ]
    for job in jobs:
        job.result()  # 예상하지 못한 오류는 숨기지 않습니다.


def attempt(label: str, work):
    """하나가 실패해도 나머지는 계속합니다."""
    try:
        return work()
    except BudgetExceeded:
        return None
    except anthropic.APIError as error:
        print(f"실패: {label} ({type(error).__name__})")
        return None


def report() -> None:
    products = load_products()
    print(f"\n상품 {len(products)}개")
    if not products:
        return
    for name in (*SHOP_FIELDS, *DETAIL_FIELDS):
        facts = [p.facts[name] for p in products if name in p.facts]
        official = f" (공식 {sum(f.official for f in facts)})" if name in DETAIL_FIELDS else ""
        print(f"  {name:<13}{len(facts):>4}  {len(facts) / len(products):>4.0%}{official}")
    linked = sum(
        bool(find_ingredients(p.facts["ingredients"].value)) for p in products if "ingredients" in p.facts
    )
    print(f"  성분 문서와 연결 {linked}  {linked / len(products):.0%}")
    for category in CATEGORIES:
        found = [p for p in products if p.category == category]
        shops = ", ".join(f"{shop} {sum(p.shop == shop for p in found)}" for shop in SHOPS)
        print(f"  {category}: {len(found)}개 (남성용 {sum(p.for_men for p in found)}개, {shops})")


def main() -> None:
    parser = argparse.ArgumentParser(description="스킨케어 상품 수집")
    parser.add_argument("--per-category", type=int, default=20, help="올리브영에서 종류마다 모을 상품 수")
    parser.add_argument("--daiso", type=int, default=6, help="다이소몰에서 종류마다 모을 상품 수")
    parser.add_argument("--men", type=int, default=8, help="크림, 클렌징처럼 공용인 종류마다 모을 남성용 상품 수")
    parser.add_argument("--budget", type=float, default=4.0, help="이번 실행에서 쓸 최대 금액(달러)")
    parser.add_argument("--details", type=int, help="이번에 상세 조사할 상품 수 (기본: 전부)")
    parser.add_argument("--report", action="store_true", help="수집하지 않고 현황만 보기")
    args = parser.parse_args()
    if not args.report:
        load_dotenv()
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise SystemExit(".env에 ANTHROPIC_API_KEY가 필요합니다.")
        with anthropic.Anthropic(api_key=key, timeout=120, max_retries=2) as client:
            researcher = Researcher(client, args.budget)
            year = date.today().year
            check_on_sale(researcher, year)  # 이미 모은 상품부터 확인해, 빠진 자리를 새 상품으로 채웁니다.
            find_ranked(researcher, args.per_category, args.men, year)
            find_products(researcher, args.per_category, year)
            find_products(researcher, args.men, year, men=True)
            find_products(researcher, args.daiso, year, shop="다이소몰")
            check_on_sale(researcher, year)
            find_details(researcher, args.details)
        print(f"쓴 돈: 약 ${researcher.spent:.2f}")
    report()


if __name__ == "__main__":
    main()
