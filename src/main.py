"""
ニュース収集・要約・配信のメインスクリプト
- 設定ファイル（config/feeds.yml）から各カテゴリのRSSフィードを取得
- 過去24時間以内の記事を収集
- Claude API（任意）で要約を生成
- HTML/Markdown形式で出力
- メール送信（任意）
"""

import html
import os
import re
import sys
import json
import yaml
import feedparser
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from dataclasses import dataclass, field
from typing import Optional
import hashlib

# ログ設定
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s'
)
logger = logging.getLogger(__name__)

# 表示・日付の基準は日本時間（GitHub Actions の実行環境は UTC のため明示する）
JST = timezone(timedelta(hours=9))


@dataclass
class Article:
    """記事データクラス"""
    title: str
    link: str
    summary: str
    published: datetime
    source: str
    category: str
    category_name: str
    ai_summary: Optional[str] = None  # ひと目で読める一行要約
    ai_points: list[str] = field(default_factory=list)  # 補足の箇条書き（最大3点）
    title_ja: Optional[str] = None

    @property
    def hash_id(self) -> str:
        """記事のユニークID（URL基準）"""
        return hashlib.md5(self.link.encode()).hexdigest()[:12]

    @property
    def is_english(self) -> bool:
        """タイトルに日本語（ひらがな・カタカナ・CJK漢字）が含まれないなら英語扱い"""
        return not re.search(r"[\u3040-\u30ff\u3400-\u9fff]", self.title)

    @property
    def display_title(self) -> str:
        """表示用タイトル（翻訳があれば翻訳版、なければ原題）"""
        # JPCERT の "Weekly Report: " は全件に付くため、見出しの判別を妨げないよう省く
        return self.title_ja or re.sub(r"^Weekly Report:\s*", "", self.title)

    @property
    def rss_summary(self) -> str:
        """RSSの概要。タイトルの繰り返しでしかない場合は空にする"""
        def normalize(text: str) -> str:
            return re.sub(r"[\W_]+", "", text).lower()

        body = normalize(self.summary)
        return "" if body in normalize(self.title) else self.summary


@dataclass
class DigestItem:
    """ページ冒頭「今日のポイント」の1項目"""
    text: str
    article: Article


class NewsCollector:
    """RSSフィードからニュースを収集する"""

    def __init__(self, config_path: str = "config/feeds.yml"):
        with open(config_path, "r", encoding="utf-8") as f:
            self.config = yaml.safe_load(f)
        self.settings = self.config["settings"]

    def collect_all(self) -> list[Article]:
        """全カテゴリから記事を収集"""
        all_articles = []
        cutoff = datetime.now(timezone.utc) - timedelta(
            hours=self.settings["hours_lookback"]
        )

        for cat_key, cat_data in self.config["categories"].items():
            logger.info(f"カテゴリ収集開始: {cat_data['name']}")
            cat_articles = []

            for feed_info in cat_data["feeds"]:
                try:
                    articles = self._parse_feed(
                        feed_info, cat_key, cat_data["name"], cutoff
                    )
                    cat_articles.extend(articles)
                    logger.info(f"  {feed_info['name']}: {len(articles)}件")
                except Exception as e:
                    logger.warning(f"  {feed_info['name']} 取得失敗: {e}")

            # 公開日時の新しい順にソート、カテゴリごとに上限を適用
            cat_articles.sort(key=lambda a: a.published, reverse=True)
            cat_articles = cat_articles[: self.settings["max_articles_per_category"]]
            all_articles.extend(cat_articles)

        # 全体の上限を適用
        all_articles.sort(key=lambda a: a.published, reverse=True)
        return all_articles[: self.settings["max_articles_total"]]

    def _parse_feed(
        self, feed_info: dict, cat_key: str, cat_name: str, cutoff: datetime
    ) -> list[Article]:
        """個別のRSSフィードをパース"""
        parsed = feedparser.parse(feed_info["url"])
        articles = []

        for entry in parsed.entries:
            published = self._extract_datetime(entry)
            if published is None or published < cutoff:
                continue

            articles.append(
                Article(
                    title=html.unescape(entry.get("title", "無題")).strip(),
                    link=entry.get("link", ""),
                    summary=self._clean_summary(entry.get("summary", "")),
                    published=published,
                    source=feed_info["name"],
                    category=cat_key,
                    category_name=cat_name,
                )
            )
        return articles

    @staticmethod
    def _extract_datetime(entry) -> Optional[datetime]:
        """エントリから公開日時を取り出す"""
        for key in ("published_parsed", "updated_parsed"):
            time_struct = entry.get(key)
            if time_struct:
                return datetime(*time_struct[:6], tzinfo=timezone.utc)
        return None

    @staticmethod
    def _clean_summary(raw: str, max_len: int = 300) -> str:
        """HTMLタグを除去して要約を整える"""
        text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
        text = re.sub(r"\s+", " ", text).strip()
        return text[:max_len] + ("..." if len(text) > max_len else "")


class AISummarizer:
    """Claude APIで日本語要約を生成（任意機能）"""

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY")
        self.enabled = bool(self.api_key)
        if self.enabled:
            try:
                from anthropic import Anthropic
                self.client = Anthropic(api_key=self.api_key)
            except ImportError:
                logger.warning("anthropic ライブラリ未インストール。要約はスキップ")
                self.enabled = False

    def summarize_batch(self, articles: list[Article]) -> None:
        """記事を一括で日本語要約（インプレース更新）。英語記事はタイトルも翻訳"""
        if not self.enabled:
            logger.info("AI要約は無効（APIキー未設定）")
            return

        en_count = sum(1 for a in articles if a.is_english)
        logger.info(f"AI要約開始: {len(articles)}件（うち英語{en_count}件は翻訳）")
        ok, fail = 0, 0
        for article in articles:
            try:
                result = self._summarize_one(article)
                summary = (result.get("summary_ja") or "").strip()
                if not summary:
                    raise ValueError("summary_ja が空")
                article.ai_summary = summary
                article.ai_points = self._clean_points(result.get("points_ja"))
                if article.is_english:
                    title_ja = (result.get("title_ja") or "").strip()
                    if title_ja:
                        article.title_ja = title_ja
                ok += 1
            except Exception as e:
                fail += 1
                logger.warning(f"要約失敗 [{article.title[:30]}]: {e}")
        logger.info(f"AI要約結果: 成功{ok}件 / 失敗{fail}件")

    def _summarize_one(self, article: Article) -> dict:
        """1記事を「一行要約＋要点」に整理。英語記事はタイトルも翻訳してJSONで返す"""
        title_rule, title_field = "", ""
        if article.is_english:
            title_rule = (
                "- title_ja: タイトルの自然な日本語訳。40字以内"
                "（固有名詞・製品名・技術用語は原語のまま可）\n"
            )
            title_field = '"title_ja": "...", '

        prompt = f"""以下のニュース記事を、エンジニアが一目で内容をつかめるように日本語で整理してください。

{title_rule}- summary_ja: 「何が起きたか」の結論を60字以内の1文で。タイトルの言い換えではなく、情報を足す
- points_ja: 補足の要点を最大3つ、各40字以内（影響・対象・必要な対応・数値を優先）

記事に書かれていないことは推測で補わず、書けることがなければ points_ja は [] にしてください。
以下のJSON形式のみで返答してください（マークダウン装飾や前置きは不要）:
{{{title_field}"summary_ja": "...", "points_ja": ["..."]}}

タイトル: {article.title}
内容: {article.summary}
"""
        return self._ask_json(prompt, max_tokens=800)

    def build_digest(self, articles: list[Article], max_items: int = 5) -> list[DigestItem]:
        """全記事から特に重要なものを選び、「今日のポイント」を作る。失敗時は空リスト"""
        if not self.enabled or not articles:
            return []

        listing = "\n".join(
            f"{i}. [{a.category_name}] {a.display_title} / {a.ai_summary or a.rss_summary}"
            for i, a in enumerate(articles)
        )
        prompt = f"""以下は今日のテックニュース一覧です。Web開発エンジニアが今日知っておくべきものを
重要な順に最大{max_items}件選び、それぞれ45字以内の日本語1文で要点を書いてください。
同じ話題は1件にまとめ、できるだけ複数のカテゴリから選んでください。
一覧に書かれていないことは補わないでください。

以下のJSON形式のみで返答してください（id は一覧の番号）:
{{"items": [{{"id": 0, "text": "..."}}]}}

{listing}
"""
        try:
            items = self._ask_json(prompt, max_tokens=1000).get("items")
            digest, used = [], set()
            for item in items if isinstance(items, list) else []:
                idx = item.get("id") if isinstance(item, dict) else None
                text = str(item.get("text") or "").strip() if isinstance(item, dict) else ""
                if type(idx) is int and 0 <= idx < len(articles) and idx not in used and text:
                    used.add(idx)
                    digest.append(DigestItem(text=text, article=articles[idx]))
            return digest[:max_items]
        except Exception as e:
            logger.warning(f"今日のポイント生成失敗: {e}")
            return []

    def _ask_json(self, prompt: str, max_tokens: int) -> dict:
        response = self.client.messages.create(
            model="claude-haiku-4-5-20251001",
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
        return self._parse_json_response(response.content[0].text)

    @staticmethod
    def _parse_json_response(text: str) -> dict:
        """Claudeの応答からJSONを抽出。前後の説明文やコードフェンスは無視する"""
        match = re.search(r"\{.*\}", text or "", re.DOTALL)
        if not match:
            raise ValueError("応答にJSONが含まれていない")
        data = json.loads(match.group(0))
        if not isinstance(data, dict):
            raise ValueError("応答がJSONオブジェクトではない")
        return data

    @staticmethod
    def _clean_points(points) -> list[str]:
        if not isinstance(points, list):
            return []
        return [p.strip() for p in points if isinstance(p, str) and p.strip()][:3]


class HTMLRenderer:
    """HTMLレポート生成"""

    # カテゴリの識別色（config/feeds.yml のキーに対応）
    CATEGORY_COLORS = {
        "ai_ml": "#6d28d9",
        "web_dev": "#0369a1",
        "dotnet": "#0f766e",
        "security": "#b91c1c",
        "gadget_tech": "#b45309",
        "nikkei": "#1e40af",
    }
    DEFAULT_COLOR = "#475569"

    def render(
        self,
        articles: list[Article],
        output_path: Path,
        digest: Optional[list[DigestItem]] = None,
    ) -> None:
        now = datetime.now(JST)
        today = f"{now:%Y年%m月%d日}（{'月火水木金土日'[now.weekday()]}）"

        # カテゴリごとにグルーピング
        grouped: dict[str, list[Article]] = {}
        for article in articles:
            grouped.setdefault(article.category_name, []).append(article)

        page = self._build_html(today, grouped, len(articles), digest or [])
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(page, encoding="utf-8")
        logger.info(f"HTML出力: {output_path}")

    def _color(self, article: Article) -> str:
        return self.CATEGORY_COLORS.get(article.category, self.DEFAULT_COLOR)

    def _render_digest(self, grouped: dict, digest: list[DigestItem]) -> str:
        """冒頭のまとめ。AIの選定がなければ各カテゴリの最新記事を並べる"""
        if digest:
            heading = "今日のポイント"
            rows = [(item.article, item.text) for item in digest]
        else:
            heading = "カテゴリ別の最新ニュース"
            rows = [(arts[0], arts[0].display_title) for arts in grouped.values()]

        items = "".join(
            f'<li><a href="#a-{a.hash_id}">'
            f'<span class="tag" style="color:{self._color(a)}">{html.escape(a.category_name)}</span>'
            f'<span class="digest-text">{html.escape(text)}</span></a></li>'
            for a, text in rows
        )
        return f"""<section class="digest" id="digest">
      <h2>{heading}</h2>
      <ol>{items}</ol>
    </section>"""

    def _build_html(
        self, date_str: str, grouped: dict, total: int, digest: list[DigestItem]
    ) -> str:
        # カテゴリセクションとフィルターボタンを構築
        sections = []
        filter_buttons = (
            '<button class="filter-btn active" aria-pressed="true" data-filter="all">すべて</button>'
        )
        for cat_name, articles in grouped.items():
            name = html.escape(cat_name)
            items = "".join(self._render_article(a) for a in articles)
            sections.append(f"""
    <section class="category" data-category="{name}">
      <h2 style="color:{self._color(articles[0])}">{name} <span class="count">{len(articles)}件</span></h2>
      <div class="articles">{items}
      </div>
    </section>""")
            filter_buttons += (
                f'<button class="filter-btn" aria-pressed="false" data-filter="{name}">'
                f'{name} <span class="count">{len(articles)}</span></button>'
            )

        return f"""<!DOCTYPE html>
<html lang="ja">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Tech News Daily - {date_str}</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Hiragino Sans", "Noto Sans JP", sans-serif;
      line-height: 1.6; color: #1f2937; background: #f4f5f7;
      padding: 1.5rem 1rem; overflow-wrap: anywhere;
    }}
    a {{ color: inherit; text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    a:focus-visible, button:focus-visible, summary:focus-visible, input:focus-visible {{
      outline: 2px solid #1d4ed8; outline-offset: 2px;
    }}
    .container {{ max-width: 1080px; margin: 0 auto; }}
    header {{
      display: flex; flex-wrap: wrap; align-items: baseline;
      gap: 0.25rem 1rem; margin-bottom: 1rem;
    }}
    header h1 {{ font-size: 1.4rem; }}
    header .meta {{ color: #4b5563; font-size: 0.95rem; }}

    .digest {{
      background: #1f2937; color: white; border-radius: 12px;
      padding: 1.25rem 1.5rem; margin-bottom: 1rem;
    }}
    .digest h2 {{ font-size: 1.1rem; margin-bottom: 0.5rem; }}
    .digest ol {{ list-style: none; }}
    .digest li + li {{ border-top: 1px solid #374151; }}
    .digest a {{ display: flex; align-items: baseline; gap: 0.75rem; padding: 0.55rem 0; }}
    .digest .tag {{
      flex: 0 0 11.5rem; background: white; border-radius: 4px; text-align: center;
      font-size: 0.75rem; font-weight: 700; padding: 0.1rem 0.5rem;
    }}
    .digest-text {{ font-size: 1.05rem; font-weight: 600; }}

    .filter-bar {{
      position: sticky; top: 0; z-index: 10; background: #f4f5f7;
      display: flex; flex-wrap: wrap; gap: 0.5rem 1rem; align-items: center;
      padding: 0.75rem 0; margin-bottom: 0.75rem;
    }}
    .filter-search {{
      flex: 1 1 160px; min-width: 0; padding: 0.45rem 0.9rem; font-size: 1rem;
      border: 1px solid #9ca3af; border-radius: 8px; background: white;
    }}
    .filter-buttons {{ display: flex; flex-wrap: wrap; gap: 0.4rem; }}
    .filter-btn {{
      padding: 0.4rem 0.8rem; font: inherit; font-size: 0.85rem; cursor: pointer;
      background: white; border: 1px solid #d1d5db; border-radius: 999px;
      color: #374151; white-space: nowrap;
    }}
    .filter-btn:hover {{ border-color: #1f2937; }}
    .filter-btn.active {{ background: #1f2937; border-color: #1f2937; color: white; }}

    .category {{ margin-bottom: 2rem; }}
    .category h2 {{ font-size: 1.15rem; margin-bottom: 0.6rem; }}
    .category h2 .count {{ color: #4b5563; font-size: 0.85rem; font-weight: normal; }}
    .articles {{
      display: grid; gap: 0.75rem;
      grid-template-columns: repeat(auto-fill, minmax(min(100%, 420px), 1fr));
    }}
    .article {{
      background: white; border: 1px solid #e5e7eb; border-radius: 10px;
      padding: 0.9rem 1.1rem; scroll-margin-top: 8rem;
    }}
    .article:target {{ border-color: #1d4ed8; box-shadow: 0 0 0 2px #bfdbfe; }}
    .article h3 {{ font-size: 1.05rem; line-height: 1.45; }}
    .article .summary {{ margin-top: 0.35rem; font-size: 0.95rem; color: #374151; }}
    .article .source {{ margin-top: 0.4rem; font-size: 0.8rem; color: #6b7280; }}
    .article details {{ margin-top: 0.4rem; font-size: 0.9rem; color: #374151; }}
    .article details summary {{ cursor: pointer; color: #1d4ed8; font-size: 0.85rem; }}
    .article details ul {{ padding-left: 1.2rem; margin-top: 0.3rem; }}
    .article details p {{ margin-top: 0.3rem; }}
    .original-title {{ font-size: 0.8rem; color: #6b7280; }}

    .no-results {{ text-align: center; padding: 3rem 1rem; color: #4b5563; }}
    footer {{ text-align: center; padding: 1rem 0; color: #6b7280; font-size: 0.85rem; }}
    .hidden {{ display: none; }}
    @media (max-width: 640px) {{
      .digest {{ padding: 1rem; }}
      .digest a {{ display: block; }}
      .digest .tag {{ display: inline-block; }}
      .digest-text {{ display: block; margin-top: 0.2rem; font-size: 1rem; }}
      .filter-search {{ flex-basis: 100%; }}
      .filter-buttons {{ flex-wrap: nowrap; overflow-x: auto; max-width: 100%; padding: 3px; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>Tech News Daily</h1>
      <div class="meta">{date_str} 全{total}件</div>
    </header>
    {self._render_digest(grouped, digest)}
    <div class="filter-bar">
      <div class="filter-buttons">{filter_buttons}</div>
      <input type="search" class="filter-search" id="searchInput" aria-label="記事を検索" placeholder="タイトル・要約・配信元で検索">
    </div>
    {"".join(sections)}
    <div class="no-results hidden" id="noResults">該当する記事がありません</div>
    <footer>Powered by GitHub Actions + Claude API</footer>
  </div>
  <script>
    (function() {{
      const searchInput = document.getElementById('searchInput');
      const noResults = document.getElementById('noResults');
      const digest = document.getElementById('digest');
      const buttons = document.querySelectorAll('.filter-btn');
      const categories = document.querySelectorAll('.category');
      let activeFilter = 'all';

      function applyFilter() {{
        const keyword = searchInput.value.trim().toLowerCase();
        let visibleCount = 0;

        categories.forEach(cat => {{
          const catName = cat.dataset.category;
          const catMatch = activeFilter === 'all' || activeFilter === catName;
          let catVisible = 0;

          cat.querySelectorAll('.article').forEach(art => {{
            const text = art.textContent.toLowerCase();
            const show = catMatch && (!keyword || text.includes(keyword));
            art.classList.toggle('hidden', !show);
            if (show) catVisible++;
          }});

          cat.classList.toggle('hidden', catVisible === 0);
          visibleCount += catVisible;
        }});

        // 絞り込み中は、隠れた記事へのリンクを含むまとめも隠す
        digest.classList.toggle('hidden', activeFilter !== 'all' || keyword !== '');
        noResults.classList.toggle('hidden', visibleCount !== 0);
      }}

      buttons.forEach(btn => {{
        btn.addEventListener('click', () => {{
          buttons.forEach(b => {{
            b.classList.toggle('active', b === btn);
            b.setAttribute('aria-pressed', String(b === btn));
          }});
          activeFilter = btn.dataset.filter;
          applyFilter();
        }});
      }});

      searchInput.addEventListener('input', applyFilter);
    }})();
  </script>
</body>
</html>"""

    @staticmethod
    def _shorten(text: str) -> str:
        """RSSの概要を先頭の1文（長ければ途中まで）に縮める"""
        first = re.split(r"(?<=。)|(?<=[.!?])\s", text, maxsplit=1)[0]
        # 日本語は1文字あたりの情報量が多いため、英語より短く切る
        limit = 80 if re.search(r"[\u3040-\u30ff\u3400-\u9fff]", first) else 160
        return first if len(first) <= limit else first[:limit].rstrip() + "…"

    def _render_article(self, a: Article) -> str:
        # 常に見える一行と、開いたときだけ見える詳細に分ける
        detail, detail_label = "", "詳しく"
        if a.ai_summary:
            lead = a.ai_summary
            detail = "".join(f"<li>{html.escape(p)}</li>" for p in a.ai_points)
            detail = f"<ul>{detail}</ul>" if detail else ""
        else:
            lead = self._shorten(a.rss_summary)
            if lead != a.rss_summary:
                detail = f"<p>{html.escape(a.rss_summary)}</p>"
        if a.title_ja:
            detail_label = "詳しく" if detail else "原題を見る"
            detail += f'<p class="original-title">原題: {html.escape(a.title)}</p>'

        summary_html = f'\n          <p class="summary">{html.escape(lead)}</p>' if lead else ""
        detail_html = (
            f"\n          <details><summary>{detail_label}</summary>{detail}</details>" if detail else ""
        )
        # RSS由来のリンクは http(s) 以外（javascript: など）を無効にする
        link = html.escape(a.link) if a.link.startswith(("http://", "https://")) else "#"
        time_str = a.published.astimezone(JST).strftime("%m/%d %H:%M")
        return f"""
        <article class="article" id="a-{a.hash_id}">
          <h3><a href="{link}" target="_blank" rel="noopener">{html.escape(a.display_title)}</a></h3>{summary_html}
          <div class="source">{html.escape(a.source)} · {time_str}</div>{detail_html}
        </article>"""


def main():
    logger.info("=== Tech News Bot 開始 ===")

    # 1. 収集
    collector = NewsCollector("config/feeds.yml")
    articles = collector.collect_all()
    logger.info(f"収集完了: 全{len(articles)}件")

    if not articles:
        logger.warning("記事が1件も収集できませんでした")
        sys.exit(0)

    # 2. AI要約（APIキーがある場合のみ）
    digest: list[DigestItem] = []
    if collector.settings.get("enable_ai_summary", False):
        summarizer = AISummarizer()
        summarizer.summarize_batch(articles)
        digest = summarizer.build_digest(articles)

    # 3. HTML出力
    today = datetime.now(JST).strftime("%Y-%m-%d")
    renderer = HTMLRenderer()
    renderer.render(articles, Path("docs/index.html"), digest)
    renderer.render(articles, Path(f"docs/archive/{today}.html"), digest)

    logger.info("=== 完了 ===")


if __name__ == "__main__":
    main()
