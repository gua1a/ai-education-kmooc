"""빅카인즈 엑셀과 시드별 판정 파일에서 공개용 기사 CSV 두 개를 만든다."""
import argparse
import csv
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def write_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def articles_from_excel(path):
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        sheet.reset_dimensions()
        records = iter(sheet.values)
        header = next(records)
        articles = []
        for row_number, values in enumerate(records, start=2):
            row = dict(zip(header, values))
            if not row["뉴스 식별자"]:
                continue
            url = row["URL"] or ""
            if url.startswith("//"):
                url = "https:" + url
            elif url.startswith("www."):
                url = "https://" + url
            # 한 기사에 여러 번 나온 단어는 한 번만 센다.
            words = {word.strip() for word in (row["키워드"] or "").split(",") if word.strip()}
            articles.append({
                "원본 행": str(row_number),
                "뉴스 식별자": str(row["뉴스 식별자"]),
                "발행일": str(row["일자"]),
                "언론사": row["언론사"],
                "기사 제목": row["제목"],
                "원문 주소": url,
                "키워드": ",".join(sorted(words)),
                "분석 제외 사유": row["분석제외 여부"] or "",
            })
        return articles
    finally:
        workbook.close()


def topic_results(source, articles):
    kept = {row["원본 행"]: row for row in articles if not row["분석 제외 사유"]}
    reviews = {row["id"]: row for row in read_csv(source / "대표30건_AI판독.csv")}
    activities = {row["original_row"]: row["activity"] for row in read_csv(source / "기사활동.csv")}
    if not activities.keys() <= reviews.keys() <= kept.keys():
        raise ValueError("판독·활동 파일의 원본 행 번호를 확인하세요.")

    results = []
    for row in read_csv(source / "기존_3시드결과.csv"):
        article_id = row["엑셀행"]
        if article_id not in kept or kept[article_id]["뉴스 식별자"] != row["뉴스 식별자"]:
            raise ValueError(f"원본과 시드별 모델 파일이 일치하지 않습니다. 엑셀 {article_id}행")
        result = {"원본 행": article_id, "뉴스 식별자": row["뉴스 식별자"]}
        for seed in (1, 2, 3):
            for field in ("주제", "최대비중", "범주"):
                name = f"시드{seed}{field}"
                result[name] = row[name]
        votes = Counter(row[f"시드{i}범주"] for i in (1, 2, 3))
        category, count = votes.most_common(1)[0]
        review = reviews.get(article_id, {})
        result.update({
            "대표 주제": category if count >= 2 else "미결정",
            "대표30건 표본": "예" if article_id in reviews else "아니오",
            "AI 예비판독 학교": review.get("school", ""),
            "AI 예비판독 실무": review.get("practical", ""),
            "비교 과제": activities.get(article_id, ""),
        })
        results.append(result)
    if len(results) != len(kept) or {r["원본 행"] for r in results} != set(kept):
        raise ValueError("제외 처리 후 기사와 시드별 기사 목록이 일치하지 않습니다.")
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path,
                        help="기사원본.xlsx, 기존_3시드결과.csv, 대표30건_AI판독.csv, 기사활동.csv가 있는 폴더")
    parser.add_argument("--out", type=Path, required=True, help="새 결과 폴더")
    args = parser.parse_args()
    articles = articles_from_excel(args.source / "기사원본.xlsx")
    results = topic_results(args.source, articles)
    if not articles or not results:
        parser.error("가공할 원본 기사나 모델 결과가 없습니다.")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.out.exists():
        parser.error("결과를 저장할 새 폴더 이름을 입력하세요.")
    with TemporaryDirectory(dir=args.out.parent) as tmp:
        bundle = Path(tmp) / "tables"
        bundle.mkdir()
        write_csv(bundle / "기사_키워드.csv", articles)
        write_csv(bundle / "기사_주제결과.csv", results)
        bundle.rename(args.out)
    print(f"기사 키워드 {len(articles)}건, 분석 대상 {len(results)}건")


if __name__ == "__main__":
    main()
