"""K-MOOC 수집 자료와 코랩의 기사별 활동 판독에서 비교용 CSV 두 개를 만든다."""
import argparse
import csv
import hashlib
import json
import re
from pathlib import Path
from tempfile import TemporaryDirectory

API = Path(__file__).resolve().parent
PROJECT = API.parent
SNAPSHOT = API / "수집입력" / "개설강좌_20261202.json"
REVIEWS = API / "수집입력" / "강좌_판독기록.csv"

# 처음 기사와 강좌를 연결할 때 적용한 다섯 활동의 표현 규칙.
TASK_TERMS = {
    "AI 답변 검증": r"(답변|응답|AI\s*결과).{0,8}(검증|교차\s*확인)|팩트\s*체크",
    "문서 작성·요약": r"보고서|회의록|제안서|자료\s*요약|문서.{0,4}(작성|요약)",
    "이미지·영상 제작": r"비주얼\s*콘텐츠|이미지.{0,6}(생성|편집|제작)|영상.{0,4}(제작|편집)",
    "데이터 분석": r"데이터.{0,4}(분석|시각화)|경제지표.{0,4}분석",
    "스토리텔링·글쓰기": r"스토리텔링|글쓰기|이야기.{0,5}(쓰기|만들기)|책\s*만들기",
}
COURSE_HEADER = [
    "강좌 ID", "강좌명", "기관", "운영 시작일", "운영 종료일",
    "학습 내용 요약", "비교용 활동 태그", "평가·이수 안내", "평가·이수 기준 또는 미확인 이유", "강좌 URL",
]
LINK_HEADER = [
    "기사 원본 행", "기사 제목", "강좌 ID", "강좌명", "공통 활동", "연결 구분", "기사 URL", "강좌 URL",
]


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as file:
        return list(csv.DictReader(file))


def index_rows(rows, key):
    indexed = {str(row[key]): row for row in rows}
    if len(indexed) != len(rows):
        raise ValueError(f"중복된 식별자가 있습니다: {key}")
    return indexed


def article_activities():
    """판독한 기사만 가져온다. 원본 행과 뉴스 식별자가 양쪽에서 일치해야 한다."""
    articles = index_rows(read_csv(PROJECT / "코랩" / "기사_키워드.csv"), "원본 행")
    topics = read_csv(PROJECT / "코랩" / "기사_주제결과.csv")
    selected = []
    for topic in topics:
        activity = topic["비교 과제"]
        if not activity:
            continue
        row_id = topic["원본 행"]
        article = articles[row_id]
        if (activity not in TASK_TERMS or topic["대표30건 표본"] != "예"
                or article["분석 제외 사유"] or article["뉴스 식별자"] != topic["뉴스 식별자"]):
            raise ValueError(f"원본 기사와 과제 판독을 대조할 수 없습니다: {row_id}행")
        selected.append((int(row_id), article, activity))
    return sorted(selected, key=lambda item: item[0])


def describe_course(course, review):
    """학습 내용과 평가 방식은 강좌 설명을 읽고 작성한 기록이다."""
    description = course.get("description") or ""
    digest = hashlib.sha256(description.encode("utf-8")).hexdigest()
    if (review is None or review["강좌명"] != course["title"]
            or review["API 설명 SHA-256"] != digest):
        # 새 개설 강좌이거나 설명이 수정됐다면 이전 판독을 적용하지 않는다.
        return "", "재판독 필요", "해당 강좌 설명에 대한 판독 기록이 없다.", description
    phrases = review["평가·이수 근거 구절"].split(" | ") if review["평가·이수 근거 구절"] else []
    if any(phrase not in description for phrase in phrases):
        raise ValueError(f"평가 근거 구절이 수집 원문과 일치하지 않습니다: {course['course_id']}")
    # 공개 강의계획을 따로 읽은 세 강좌는 당시 코드처럼 그 설명에서 활동 표현을 찾는다.
    activity_description = review["공식 강의계획 보완 설명"] or description
    return (review["학습 내용 요약"], "명시" if phrases else "미확인",
            review["판독 내용"], activity_description)


def build_tables(snapshot):
    courses = index_rows(json.loads(snapshot.read_text(encoding="utf-8")), "course_id")
    reviews = index_rows(read_csv(REVIEWS), "강좌 ID")
    selected_articles = article_activities()
    catalog, links = [], []
    for course_id in sorted(courses, key=int):
        course = courses[course_id]
        summary, status, reason, description = describe_course(course, reviews.get(course_id))
        text = f"{course['title']} {description}"
        activities = {name for name, pattern in TASK_TERMS.items() if re.search(pattern, text, re.I)}
        catalog.append([
            course_id, course["title"], course["institution"], course["start_date"], course["end_date"],
            summary, " / ".join(sorted(activities)), status, reason, course["url"],
        ])
        for row_id, article, activity in selected_articles:
            if activity in activities:
                links.append([
                    row_id, article["기사 제목"], course_id, course["title"], activity,
                    "별개 강좌에서 유사 과제를 확인", article["원문 주소"], course["url"],
                ])
    links.sort(key=lambda row: (row[0], int(row[2])))
    return catalog, links


def write_csv(path, header, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(header)
        for row in rows:
            writer.writerow(["'" + value if isinstance(value, str) and value.startswith(
                ("=", "+", "-", "@", "\t", "\r")) else value for value in row])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT, help="수집 코드가 정리한 강좌 JSON")
    parser.add_argument("--out", type=Path, default=PROJECT / "재현결과" / "강좌가공", help="재현 결과 폴더")
    args = parser.parse_args()
    catalog, links = build_tables(args.snapshot)
    destination = args.out.resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temp:
        staged = Path(temp) / "가공"
        staged.mkdir()
        write_csv(staged / "강좌_목록.csv", COURSE_HEADER, catalog)
        write_csv(staged / "기사_강좌_연결.csv", LINK_HEADER, links)
        if destination.is_dir():
            if not all((destination / f.name).is_file() and (destination / f.name).read_bytes() == f.read_bytes()
                       for f in staged.iterdir()):
                parser.exit(1, "결과가 다른 폴더가 이미 있습니다. --out으로 새 폴더를 지정하세요.\n")
        else:
            staged.rename(destination)
    print(f"강좌 {len(catalog)}개, 기사–강좌 {len(links)}쌍. 저장 위치: {destination}")


if __name__ == "__main__":
    main()
