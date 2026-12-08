"""引文摘录的解析工具：只承认段落 <p> 与强调 <em> 两种语义。

历史反馈里的标记是按字面录入的，可能混着普通包装标签、自定义属性和
HTML 实体。解析时把未获批准的标签就地拆开、属性全部丢弃，实体只解码
一次，保证同一段原文无论解析多少次结果都一致。
"""
from __future__ import annotations

from html.parser import HTMLParser


class _CitationParser(HTMLParser):
    """把按字面录入的引文标记解析成有序段落。

    每个段落是 (文字, 是否强调) 的序列。convert_charrefs 让 &amp; 这类
    实体只解码一次；未获批准的标签透明拆开，其中的文字按普通文字保留。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[list[tuple[str, bool]]] = []
        self._current: list[tuple[str, bool]] = []
        self._emphasis_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "p":
            self._flush()
        elif tag == "em":
            self._emphasis_depth += 1
        # 其他标签视为普通包装：不新开段落，也不丢弃其中的文字

    def handle_endtag(self, tag: str) -> None:
        if tag == "p":
            self._flush()
        elif tag == "em" and self._emphasis_depth:
            self._emphasis_depth -= 1

    def handle_data(self, data: str) -> None:
        if data:
            self._current.append((data, self._emphasis_depth > 0))

    def _flush(self) -> None:
        # 段落之间的纯空白只是排版噪音，不构成段落
        if any(text.strip() for text, _ in self._current):
            self.blocks.append(self._current)
        self._current = []

    def close(self) -> None:
        super().close()
        self._flush()


def parse_citation(content: str) -> list[list[tuple[str, bool]]]:
    """把引文原文解析成有序段落；每段是 (文字, 是否强调) 的序列。"""
    parser = _CitationParser()
    parser.feed(content or "")
    parser.close()
    return parser.blocks


def extract_paragraphs(content: str) -> list[str]:
    """按录入顺序返回各段文字（实体已解码一次）。"""
    return ["".join(text for text, _ in block) for block in parse_citation(content)]


def extract_emphasis(content: str) -> list[str]:
    """按出现顺序返回获准强调的文字，去重但保持先后。"""
    seen: list[str] = []
    for block in parse_citation(content):
        for text, emphasized in block:
            if emphasized and text.strip() and text not in seen:
                seen.append(text)
    return seen
