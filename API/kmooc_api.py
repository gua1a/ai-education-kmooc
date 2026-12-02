"""K-MOOC 공개 강좌 목록을 순회하고 제목과 학습기간을 기준으로 상세 정보를 수집한다.

2026-12-02 수집에 사용한 API 파서와 선정 기준을 사용한다.
실시간 수집에는 KMOOC_SERVICE_KEY 환경변수가 필요하다.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import ssl
import sys
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from html.parser import HTMLParser
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree


API_ROOT = "https://apis.data.go.kr/B552881/kmooc_v2_0"
LIST_OPERATION = "courseList_v2_0"
DETAIL_OPERATION = "courseDetail_v2_0"
KEY_ENV = "KMOOC_SERVICE_KEY"
KOREA_TIME = timezone(timedelta(hours=9))
PAGE_SIZE = 100
TOPIC_TERMS = (
    "생성형 AI", "생성형 인공지능", "생성 AI", "생성 인공지능", "생성형 인공 지능",
    "Generative AI", "Generative Artificial Intelligence", "GenAI",
    "ChatGPT", "챗GPT", "챗지피티", "프롬프트 엔지니어링",
    "Prompt Engineering", "거대언어모델", "대규모언어모델", "Large Language Model",
)


class KmoocError(RuntimeError):
    """A collection failure safe to display to the user."""


def _canonical(text):
    return re.sub(r"[\s_\-]", "", unicodedata.normalize("NFKC", str(text)).casefold())


def _find(fields, aliases):
    """Preserve the original source field name for traceability."""
    keys = {_canonical(k): k for k in fields}
    for alias in aliases:
        key = keys.get(_canonical(alias))
        if key is not None and fields[key] not in ("", None):
            return key, fields[key]
    return "", ""


ID = ("courseId", "id", "강좌 고유번호", "강좌 ID")
TITLE = ("courseName", "courseTitle", "fullName", "title", "name", "강좌명", "강좌 이름")
ORG = ("orgName", "organizationName", "institutionName", "institution", "orgNm", "기관명",
       "제공 기관", "운영 기관")
START = ("study_start", "learningStartDate", "courseStartDate", "studyStartDate", "startDate", "start",
         "학습 시작일", "학습 시작일자", "강좌 시작일")
END = ("study_end", "learningEndDate", "courseEndDate", "studyEndDate", "endDate", "end",
       "학습 종료일", "학습 종료일자", "강좌 종료일")
ABOUT = ("courseDescription", "courseIntro", "summary", "description", "overview",
         "강좌 소개", "강좌 개요", "강좌 설명")
TARGET = ("targetAudience", "intendedAudience", "targetLearners", "audience", "courseTarget",
          "learningTarget", "교육 대상", "수강 대상", "학습 대상", "학습 대상자")
ASSESSMENT_METHOD = ("assessmentMethod", "evaluationMethod", "gradingPolicy", "assessmentCriteria",
                     "evaluationCriteria", "평가 방법", "평가 방식", "평가 기준", "평가 안내")
COMPLETION_CRITERIA = ("completionCriteria", "completionRequirements", "passingCriteria",
                       "이수 기준", "이수 조건", "수료 기준", "수료 조건")
URL = ("courseUrl", "url", "link", "강좌 접근 주소")


def _term_match(title):
    key = _canonical(title)
    for term in TOPIC_TERMS:
        if _canonical(term) in key:
            return term
    if re.search(r"(?<![a-z0-9])llms?(?![a-z0-9])", title, re.I):
        return "LLM"
    return ""


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = False

    def handle_data(self, value):
        if not self.hidden:
            self.parts.append(value)


def _plain(value):
    if value == "" or value is None:
        return ""
    if not isinstance(value, (str, int, float)):
        raise KmoocError("강좌 항목의 자료형이 변경되었습니다.")
    parser = _TextParser()
    parser.feed(str(value))
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _day(value):
    if str(value).strip() in ("", "0", "00000000", "0000-00-00"):
        return None
    raw = str(value).strip()
    if re.fullmatch(r"\d{10}|\d{13}", raw):
        timestamp = int(raw) / (1000 if len(raw) == 13 else 1)
        return datetime.fromtimestamp(timestamp, KOREA_TIME).date()
    match = re.match(r"^(\d{4})[-./]?(\d{2})[-./]?(\d{2})(?:$|[T\s.])", raw)
    if match:
        try:
            return date(*(int(n) for n in match.groups()))
        except ValueError:
            pass
    raise KmoocError("응답의 학습기간 날짜 형식을 확인할 수 없습니다.")


@lru_cache(maxsize=1)
def _tls_context():
    context = ssl.create_default_context()
    if (sys.platform == "darwin" and not context.cert_store_stats()["x509_ca"]
            and not ssl.get_default_verify_paths().capath
            and not any(os.environ.get(name) for name in ("SSL_CERT_FILE", "SSL_CERT_DIR"))
            and os.path.isfile("/etc/ssl/cert.pem")):
        context.load_verify_locations(cafile="/etc/ssl/cert.pem")
    return context


def _request(operation, params, key):
    query = urlencode({"ServiceKey": key, **params})
    request = Request(f"{API_ROOT}/{operation}?{query}", headers={"Accept": "application/json"})
    for attempt in range(3):
        try:
            with urlopen(request, timeout=30, context=_tls_context()) as response:
                content = response.read()
            break
        except HTTPError as error:
            status = error.code
            error.close()
            if status in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 ** attempt)
                continue
            raise KmoocError(f"K-MOOC API HTTP {status}. 활용신청·인증 또는 서비스 상태를 확인하세요.") from None
        except (URLError, OSError) as error:
            reason = error.reason if isinstance(error, URLError) else error
            if isinstance(reason, ssl.SSLCertVerificationError):
                raise KmoocError(f"apis.data.go.kr 인증서 검증 실패 (검증 코드 {reason.verify_code}).") from None
            if isinstance(reason, ssl.SSLError):
                raise KmoocError("apis.data.go.kr 서버와 TLS 보안 연결을 설정하지 못했습니다.") from None
            if attempt == 2:
                if isinstance(reason, socket.gaierror):
                    raise KmoocError("DNS 조회 실패: apis.data.go.kr의 IP 주소를 찾지 못했습니다.") from None
                if isinstance(reason, TimeoutError):
                    raise KmoocError("apis.data.go.kr 연결 또는 응답 읽기 시간 초과 (30초).") from None
                if isinstance(reason, ConnectionRefusedError):
                    raise KmoocError("apis.data.go.kr 연결이 거부됐습니다.") from None
                errno = getattr(reason, "errno", None)
                detail = f" (OS 오류 {errno})" if isinstance(errno, int) else ""
                raise KmoocError(f"apis.data.go.kr 연결이 끊기거나 열리지 않았습니다{detail}.") from None
            time.sleep(2 ** attempt)
    try:
        return json.loads(content)
    except (UnicodeError, ValueError):
        # Gateway errors may be XML even when the dataset normally returns JSON.
        try:
            document = ElementTree.fromstring(content)
            code = document.findtext(".//returnReasonCode") or document.findtext(".//resultCode") or ""
        except ElementTree.ParseError:
            code = ""
        if re.fullmatch(r"\d{1,3}", code):
            raise KmoocError(f"K-MOOC API 오류 코드 {code}. 인증키와 활용신청 상태를 확인하세요.") from None
        raise KmoocError("K-MOOC API가 예상한 JSON을 반환하지 않았습니다.") from None


def _unpack(payload, *, detail=False):
    """Identify a course-list container; do not mistake an error for an empty page."""
    total = None
    for _ in range(8):
        if isinstance(payload, list):
            if not all(isinstance(row, dict) for row in payload):
                break
            if total == 0 and payload:
                raise KmoocError("전체 건수는 0인데 강좌 목록에 자료가 있습니다.")
            return payload, total
        if not isinstance(payload, dict):
            break
        code = _find(payload, ("resultCode", "returnReasonCode"))[1]
        header = payload.get("header", {})
        if not code and isinstance(header, dict):
            code = _find(header, ("resultCode", "returnReasonCode"))[1]
        if code != "" and str(code).strip().upper() not in ("0", "00", "0000", "200", "SUCCESS"):
            safe_code = str(code) if re.fullmatch(r"[0-9]{1,4}", str(code)) else "미확인"
            raise KmoocError(f"K-MOOC API 오류 코드 {safe_code}. 서비스 상태와 키 승인을 확인하세요.")
        counters = ("totalCount", "total", "totalElements", "count")
        _, count = _find(payload, counters)
        if count == "" and isinstance(header, dict):
            _, count = _find(header, counters)
        if not detail and str(count).isdigit():
            total = int(count)
        # A single-course detail response may omit id and name in results.
        if detail and "results" in payload:
            results = payload["results"]
            if isinstance(results, dict):
                return [results], None
            if isinstance(results, list) and all(isinstance(row, dict) for row in results):
                return results, None
            if results is None:
                return [], None
        if _find(payload, ID)[0] and _find(payload, TITLE)[0]:
            if total == 0:
                raise KmoocError("전체 건수는 0인데 강좌 목록에 자료가 있습니다.")
            return [payload], total
        containers = ("response", "body", "items", "item", "courseList", "courses",
                      "list", "results", "data", "content", "course", "result")
        child = next((key for key in containers
                      if key in payload and isinstance(payload[key], (dict, list))), None)
        if child is None:
            # A zero-result list may omit items or return an empty string/null.
            empty_keys = {"totalcount", "total", "totalelements", "count", "header", "resultcode",
                          "resultmsg", "returnreasoncode", "page", "size", "pageno", "numofrows"}
            if total == 0 and all(_canonical(key) in empty_keys or
                                  (key in containers and value in ("", None)) for key, value in payload.items()):
                return [], total
            break
        payload = payload[child]
    raise KmoocError("강좌 응답 구조가 예상과 다릅니다. 현재 결과를 저장하지 않았습니다.")


def _assessment_text(fields, aliases):
    for alias in aliases:
        name, raw = _find(fields, (alias,))
        if not isinstance(raw, str) or re.fullmatch(r"\s*<a\b[^>]*>.*</a>\s*", raw, re.I | re.S):
            continue
        value = _plain(raw)
        if value and not re.fullmatch(r"(?:https?://|www\.)\S+", value, re.I):
            return name, value
    return "", ""


def _record(list_item, detail_item, course_id, term):
    pairs = {}
    for key, aliases in (("course_id", ID), ("title", TITLE), ("institution", ORG),
                         ("start_date", START), ("end_date", END), ("description", ABOUT),
                         ("target", TARGET), ("url", URL)):
        name, value = _find(detail_item, aliases)
        pairs[key] = (name, value) if name else _find(list_item, aliases)
    record = {key: _plain(value) for key, (_, value) in pairs.items()}
    for key in ("start_date", "end_date"):
        day = _day(pairs[key][1])
        if not day:
            name, raw = _find(list_item, START if key == "start_date" else END)
            if name:
                pairs[key] = (name, raw)
                day = _day(raw)
        record[key] = day.isoformat() if day else ""
    record["course_id"] = course_id
    record["matched_term"] = term
    record["source_fields"] = {key: name for key, (name, _) in pairs.items() if name}
    # 구조화된 평가·이수 필드를 먼저 읽는다. 강좌 설명에 적힌 평가 기준은 가공 단계에서 따로 판독한다.
    assessment = []
    assessment_fields = []
    for label, aliases in (("평가", ASSESSMENT_METHOD), ("이수", COMPLETION_CRITERIA)):
        for fields in (detail_item, list_item):
            name, value = _assessment_text(fields, aliases)
            if name:
                assessment.append(f"{label}: {value}")
                assessment_fields.append(name)
                break
    record["assessment"] = " / ".join(assessment)
    if assessment_fields:
        record["source_fields"]["assessment"] = " / ".join(assessment_fields)
    parsed = urlsplit(record["url"])
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        record["url"] = "https://www.kmooc.kr/view/course/detail/" + quote(course_id, safe="")
        record["source_fields"]["url"] = "K-MOOC 강좌 ID로 구성"
    return record


def collect_courses(start_date="2026-08-11", end_date="2026-11-11"):
    """Return (course dicts, metadata) for inclusive, overlapping learning dates.

    Only titles in the current public catalog are screened. Credentials come
    from the process environment. This function performs no writes.
    """
    since, until = date.fromisoformat(start_date), date.fromisoformat(end_date)
    if since > until:
        raise ValueError("시작일이 종료일보다 늦습니다.")
    key = unquote(os.environ.get(KEY_ENV, "").strip())
    if not key:
        raise KmoocError(f"{KEY_ENV} 환경변수에 공공데이터포털 인증키를 설정하세요.")
    records, seen, missing = [], set(), []
    candidates = 0
    private_skipped = 0
    page = 1
    expected_total = None
    while True:
        payload = _request(LIST_OPERATION, {"Page": page, "Size": PAGE_SIZE}, key)
        rows, count = _unpack(payload)
        if count is not None:
            if expected_total is not None and count != expected_total:
                raise KmoocError("수집 중 목록의 전체 건수가 변경되었습니다. 다시 실행하세요.")
            expected_total = count
        if not rows:
            if expected_total is not None and len(seen) < expected_total:
                raise KmoocError("목록의 일부 페이지만 반환됐습니다. 다시 실행하세요.")
            break
        new_on_page = 0
        for item in rows:
            course_id = str(_find(item, ID)[1]).strip()
            title = _plain(_find(item, TITLE)[1])
            if not course_id or not title:
                raise KmoocError("강좌 목록에서 강좌 ID 또는 이름을 읽을 수 없습니다.")
            if course_id in seen:
                continue
            seen.add(course_id)
            new_on_page += 1
            term = _term_match(title)
            if not term:
                continue
            candidates += 1
            if str(_find(item, ("public_yn",))[1]).strip().upper() == "N":
                private_skipped += 1
                continue
            # 목록에서 이미 기간이 맞지 않는 강좌는 상세 요청을 생략한다.
            list_start = _day(_find(item, START)[1])
            list_end = _day(_find(item, END)[1])
            if list_start and list_end and list_end < list_start:
                raise KmoocError(f"강좌 {course_id}의 학습 종료일이 시작일보다 빠릅니다.")
            if (list_start and list_start > until) or (list_end and list_end < since):
                continue
            details, _ = _unpack(_request(DETAIL_OPERATION, {"CourseId": course_id}, key), detail=True)
            if not details:
                detail_item = {}
            elif len(details) == 1 and not _find(details[0], ID)[0]:
                detail_item = details[0]
            else:
                found = [row for row in details if str(_find(row, ID)[1]).strip() == course_id]
                if len(found) != 1:
                    raise KmoocError(f"강좌 {course_id}의 목록과 상세 응답 ID가 일치하지 않습니다.")
                detail_item = found[0]
            record = _record(item, detail_item, course_id, term)
            if not record["start_date"] or not record["end_date"]:
                missing.append(course_id)
                continue
            if record["end_date"] < record["start_date"]:
                raise KmoocError("강좌의 학습 종료일이 시작일보다 빠릅니다.")
            if record["start_date"] <= until.isoformat() and record["end_date"] >= since.isoformat():
                records.append(record)
        if not new_on_page:
            raise KmoocError("같은 목록 페이지가 반복되어 전체 수집 여부를 확인할 수 없습니다.")
        if expected_total is not None and len(seen) >= expected_total:
            if len(seen) != expected_total:
                raise KmoocError("수집한 고유 강좌 수와 목록의 전체 건수가 다릅니다.")
            break
        page += 1
    metadata = {
        "source": "국가평생교육진흥원 K-MOOC 강좌정보 API v2",
        "source_url": "https://www.data.go.kr/data/15042355/openapi.do",
        "retrieved_at": datetime.now(KOREA_TIME).isoformat(timespec="seconds"),
        "period_start": since.isoformat(), "period_end": until.isoformat(),
        "coverage": "수집 시 공개 목록에서 강좌명으로 검색. 운영기간이 겹치는 강좌를 포함하며 과거 비공개·삭제 강좌는 누락될 수 있다.",
        "screened_field": "강좌명", "keywords": list(TOPIC_TERMS) + ["LLM", "LLMs"],
        "list_pages_requested": page, "listed_unique_courses": len(seen), "title_matches": candidates,
        "undated_course_ids": missing, "private_title_matches_skipped": private_skipped,
        "included": len(records),
    }
    return records, metadata


def save_collection(output, records, metadata):
    """두 JSON을 다 쓴 다음 하나의 새 폴더로 옮긴다."""
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as temporary:
        staged = Path(temporary) / "ready"
        staged.mkdir()
        for name, data in (("API_수집강좌.json", records), ("수집기록.json", metadata)):
            (staged / name).write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        if os.path.lexists(output):
            raise FileExistsError(f"이미 존재하는 결과 경로입니다: {output}")
        staged.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", default="2026-08-11", help="기사 발행 기간 시작일 (YYYY-MM-DD)")
    parser.add_argument("--end", default="2026-11-11", help="기사 발행 기간 종료일 (YYYY-MM-DD)")
    parser.add_argument("--output", required=True, type=Path, help="새 결과를 저장할 폴더 경로")
    args = parser.parse_args()
    if os.path.lexists(args.output):
        parser.error("--output에는 아직 존재하지 않는 새 폴더를 지정하세요.")
    try:
        records, metadata = collect_courses(args.start, args.end)
        save_collection(args.output, records, metadata)
    except (ValueError, OSError, KmoocError) as error:
        parser.exit(1, f"수집 실패: {error}\n")
    print(f"목록 {metadata['list_pages_requested']}쪽 · 고유 강좌 {metadata['listed_unique_courses']}개")
    print(f"강좌명 일치 {metadata['title_matches']}개 · 기간이 겹친 강좌 {len(records)}개")
    print(f"결과 폴더: {args.output}")


if __name__ == "__main__":
    main()
