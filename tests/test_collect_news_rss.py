# -*- coding: utf-8 -*-
import http.client
import importlib.util
import io
import os
import shutil
import socket
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "collect_news_rss", ROOT / "scripts" / "collect_news_rss.py"
)
NEWS = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(NEWS)


class RelevanceRulesTest(unittest.TestCase):
    def assert_status(self, title, expected):
        result = NEWS.classify_title_relevance(title)
        self.assertEqual(expected, result["status"], result)

    def test_explicit_incheon_school_and_student(self):
        self.assert_status("인천 관내 학교 학생, 전국대회 대상", "likely_relevant")
        self.assert_status("인천의 학생, 과학경진대회 우승", "likely_relevant")
        self.assert_status("인천에 있는 고등학교 학생 선행", "likely_relevant")

    def test_official_gun_gu_school_and_student(self):
        self.assert_status("남동구 중학생 3명, 시민 구조", "likely_relevant")
        self.assert_status("서해구 학교 보건교사 응급대응 교육", "likely_relevant")
        self.assert_status("검단구 학생, 발명대회 수상", "likely_relevant")

    def test_local_government_event_requires_education_office_or_school_link(self):
        standalone = NEWS.classify_title_relevance(
            "인천 미추홀구, 초등학생 체력왕 선발"
        )
        self.assertEqual("likely_irrelevant", standalone["status"])
        self.assertIn(
            "local_government_without_education_link", standalone["reasons"]
        )
        self.assert_status(
            "학생·학부모가 함께 가꾼 지역 환경… 서해구, 모범 자원봉사자 41명 표창",
            "likely_irrelevant",
        )
        self.assert_status(
            "미추홀구, 인천교육청과 학교 체력증진 협약", "likely_relevant"
        )
        self.assert_status(
            "서해구, 신현초등학교와 학생안전 체험행사 운영", "likely_relevant"
        )

    def test_verified_locality_candidates(self):
        self.assert_status("송도 고교생, 국제과학대회 우승", "likely_relevant")
        self.assert_status("청라 학생 선행 미담", "likely_relevant")

    def test_location_only_business_story_is_irrelevant(self):
        result = NEWS.classify_title_relevance(
            "쿠팡, 인천 물류센터 화재 피해 판매자 재고 전액 보상"
        )
        self.assertEqual("likely_irrelevant", result["status"])
        self.assertIn("location_without_education_subject", result["reasons"])
        no_location = NEWS.classify_title_relevance(
            "쿠팡CFS, 화재 피해 판매자 재고 전액 보상"
        )
        self.assertEqual("likely_irrelevant", no_location["status"])
        self.assertIn(
            "commercial_context_without_education_subject", no_location["reasons"]
        )

    def test_education_response_to_same_incident_is_relevant(self):
        self.assert_status(
            "도성훈 인천시교육감, 신현초 임시주거시설 운영 점검",
            "likely_relevant",
        )
        self.assert_status(
            "인천신현초 학생·주민 위한 화재 대피시설 운영",
            "likely_relevant",
        )

    def test_low_context_school_or_student_title_stays_reviewable(self):
        self.assert_status("갑룡초 학생, 전국대회 입상", "needs_review")
        self.assert_status("전국 학생 대상 공모전 개최", "needs_review")

    def test_q6_q7_query_coverage(self):
        self.assertEqual(24, len(NEWS.AREA_QUERIES))
        self.assertEqual(4, len(NEWS.LOCALITY_QUERIES))
        queries = {query for _, query in NEWS.QUERIES}
        for query in (
            "인천 학교",
            "인천 학생",
            "강화군 학교",
            "옹진군 학생",
            "제물포구 학교",
            "서해구 학생",
            "검단구 학교",
            "송도 학생",
            "청라 학교",
        ):
            self.assertIn(query, queries)

    def test_collector_candidates_are_private_until_body_verification(self):
        self.assertFalse(NEWS.DEFAULT_PUBLICATION_ELIGIBLE)
        collector = (ROOT / "scripts" / "collect_news_rss.py").read_text(encoding="utf-8")
        self.assertIn('"publication_eligible": DEFAULT_PUBLICATION_ELIGIBLE', collector)

    def test_runner_defaults_to_gpt_5_6_sol(self):
        runner = (ROOT / "scripts" / "run-daily-news-picker.ps1").read_text(encoding="utf-8")
        self.assertIn('[string]$Model = "gpt-5.6-sol"', runner)
        self.assertNotIn('[string]$Model = "gpt-5.5"', runner)

    def test_runner_repairs_categorized_report_into_required_main_section(self):
        runner_path = ROOT / "scripts" / "run-daily-news-picker.ps1"
        runner = runner_path.read_text(encoding="utf-8")
        self.assertIn("[string]$ValidateReportPath", runner)
        pwsh = shutil.which("pwsh")
        self.assertIsNotNone(pwsh, "PowerShell 7 is required for runner validation")
        report = """# 인천교육청 언론보도 현황

- 보고일: 2026. 8. 21.(금)
- 점검 범위: 2026-08-20 05:00 ~ 2026-08-21 05:00 (Asia/Seoul)

## 주요 정책·현안

■ 정책 기사 - 테스트매체
https://example.com/policy

## 직속기관·도서관·교육문화

■ 기관 기사 - 테스트매체
https://example.com/institution

## 검증 메모

- 점검 범위 확인 완료
"""
        with tempfile.TemporaryDirectory() as temp_dir:
            cache = Path(temp_dir) / ".codex/skills/daily-news-picker/cache"
            cache.mkdir(parents=True)
            (cache / "holidays-kr-2026.json").write_text("[]", encoding="utf-8")
            report_path = Path(temp_dir) / "report.md"
            html_path = Path(temp_dir) / "report.html"
            report_path.write_text(report, encoding="utf-8")
            completed = subprocess.run(
                [
                    pwsh,
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(runner_path),
                    "-BasePath",
                    temp_dir,
                    "-ReportDate",
                    "2026-08-21",
                    "-ValidateReportPath",
                    str(report_path),
                    "-ValidationHtmlOutputPath",
                    str(html_path),
                ],
                capture_output=True,
                stdin=subprocess.DEVNULL,
                env={**os.environ, "USERPROFILE": temp_dir},
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )

            self.assertEqual(0, completed.returncode, completed.stderr or completed.stdout)
            repaired = report_path.read_text(encoding="utf-8")
            self.assertIn("## 주요 언론보도", repaired)
            self.assertIn("### 주요 정책·현안", repaired)
            self.assertIn("### 직속기관·도서관·교육문화", repaired)
            self.assertIn("## 검증 메모", repaired)
            self.assertTrue(html_path.is_file())
            rendered = html_path.read_text(encoding="utf-8")
            self.assertIn("<!doctype html>", rendered)
            self.assertIn("주요 언론보도", rendered)

    def test_runner_prompt_requires_exact_main_section_hierarchy(self):
        runner = (ROOT / "scripts" / "run-daily-news-picker.ps1").read_text(encoding="utf-8")
        self.assertIn('"## 주요 언론보도" 헤더를 정확히 한 번', runner)
        self.assertIn('분류 제목을 사용할 경우에는 그 아래 "###" 헤더', runner)

    def test_runner_retry_includes_failed_validation_fields(self):
        runner = (ROOT / "scripts" / "run-daily-news-picker.ps1").read_text(encoding="utf-8")
        self.assertIn("$lastValidationFailures", runner)
        self.assertIn("이전 출력 검증 실패 항목:", runner)
        self.assertIn("$retryPrompt", runner)

class OriginalUrlResolutionTest(unittest.TestCase):
    def test_resolves_articles_with_bounded_workers_and_preserves_order(self):
        articles = [
            {
                "google_url": f"https://news.google.com/articles/{index}",
                "original_url": f"https://news.google.com/articles/{index}",
                "url_status": "구글뉴스",
            }
            for index in range(3)
        ]

        def fake_resolve(url):
            return url.replace("https://news.google.com/articles/", "https://example.com/")

        with mock.patch.object(NEWS, "resolve_original_url", side_effect=fake_resolve):
            resolved = NEWS.resolve_article_urls(articles, max_workers=2)

        self.assertEqual(3, resolved)
        self.assertEqual(
            ["https://example.com/0", "https://example.com/1", "https://example.com/2"],
            [article["original_url"] for article in articles],
        )
        self.assertTrue(all(article["url_status"] == "복원" for article in articles))

    def test_only_candidates_likely_to_be_selected_are_resolved_up_front(self):
        def candidate(hint, *queries):
            return {"relevance_hint": hint, "queries": list(queries)}

        source = "SOURCE:site:press.example 인천교육청"
        for expected, article in [
            (True, candidate("likely_irrelevant", "Q1:인천교육청")),       # 기관 검색에 잡히면 제목 판정과 무관
            (True, candidate("needs_review", "Q5:인천 교육연수원", source)),
            (True, candidate("likely_relevant", source)),
            (True, candidate("likely_relevant", "Q6:남동구 학교")),
            (True, candidate("needs_review", "Q7:송도 학생")),
            (False, candidate("likely_irrelevant", "Q6:남동구 학교")),
            (False, candidate("needs_review", source)),
            (False, candidate("likely_irrelevant", source)),
        ]:
            with self.subTest(article=article):
                self.assertEqual(expected, NEWS.should_resolve(article))


class GoogleRequestLimitTest(unittest.TestCase):
    """2026-12-04 실측(요청 폭주 → HTTP 429 → 복원 0건)의 재발 방지."""

    def setUp(self):
        throttle = mock.patch.object(NEWS, "GOOGLE_THROTTLE", NEWS.GoogleThrottle(0, 10))
        self.throttle = throttle.start()
        self.addCleanup(throttle.stop)
        sleep = mock.patch.object(NEWS.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def waits(self):
        """재시도 전 대기(초). 대기는 monotonic 시계 기준으로 계산되므로 반올림해 비교한다."""
        return [round(call.args[0]) for call in self.sleep.call_args_list]

    @staticmethod
    def too_many_requests(retry_after=None):
        headers = http.client.HTTPMessage()
        if retry_after is not None:
            headers["Retry-After"] = retry_after
        return urllib.error.HTTPError("https://news.google.com/rss", 429, "Too Many Requests", headers, None)

    def test_429_waits_for_retry_after_and_then_succeeds(self):
        responses = [self.too_many_requests("3"), io.BytesIO(b"ok")]
        with mock.patch.object(NEWS.urllib.request, "urlopen", side_effect=responses) as urlopen:
            with NEWS.google_urlopen("request", timeout=5) as response:
                self.assertEqual(b"ok", response.read())
        self.assertEqual(2, urlopen.call_count)
        self.assertEqual([3], self.waits())
        self.assertEqual(7, self.throttle.budget)
        self.assertFalse(self.throttle.blocked)

    def test_exhausted_budget_or_long_retry_after_fails_fast_and_stops_resolution(self):
        for budget, retry_after in ((1, None), (100, "3600")):
            with self.subTest(budget=budget, retry_after=retry_after):
                self.throttle.budget, self.throttle.blocked = budget, False
                self.sleep.reset_mock()
                with mock.patch.object(NEWS.urllib.request, "urlopen",
                                       side_effect=self.too_many_requests(retry_after)) as urlopen:
                    with self.assertRaises(urllib.error.HTTPError):
                        NEWS.google_urlopen("request", timeout=5)
                self.assertEqual(1, urlopen.call_count)
                self.sleep.assert_not_called()
                self.assertTrue(self.throttle.blocked)
                articles = [{"google_url": "https://news.google.com/articles/1", "url_status": "미복원"}]
                with mock.patch.object(NEWS, "resolve_original_url") as resolve:
                    self.assertEqual(0, NEWS.resolve_article_urls(articles))
                resolve.assert_not_called()

    def test_repeated_429_gives_up_after_three_attempts(self):
        with mock.patch.object(NEWS.urllib.request, "urlopen",
                               side_effect=[self.too_many_requests() for _ in range(3)]) as urlopen:
            with self.assertRaises(urllib.error.HTTPError):
                NEWS.google_urlopen("request", timeout=5)
        self.assertEqual(3, urlopen.call_count)
        self.assertEqual([2, 5], self.waits())
        self.assertEqual(3, self.throttle.budget)

    def test_other_http_errors_are_not_retried(self):
        error = urllib.error.HTTPError("https://news.google.com/rss", 404, "Not Found", http.client.HTTPMessage(), None)
        with mock.patch.object(NEWS.urllib.request, "urlopen", side_effect=error) as urlopen:
            with self.assertRaises(urllib.error.HTTPError):
                NEWS.google_urlopen("request", timeout=5)
        self.assertEqual(1, urlopen.call_count)
        self.sleep.assert_not_called()


class TimeBudgetAndNetworkWaitTest(unittest.TestCase):
    """러너의 강제 종료(결과 전부 폐기)와 시작 직후 DNS 실패(2026-10~11 실측 7일)의 재발 방지."""

    REQUEST = urllib.request.Request("https://news.google.com/rss")
    DNS_FAILURE = urllib.error.URLError(socket.gaierror(11001, "getaddrinfo failed"))

    def setUp(self):
        for name, value in (("GOOGLE_THROTTLE", NEWS.GoogleThrottle(0, 10)), ("TIME_BUDGET", NEWS.TimeBudget()),
                            ("NETWORK", NEWS.NetworkGate(10))):
            patcher = mock.patch.object(NEWS, name, value)
            setattr(self, name.lower(), patcher.start())
            self.addCleanup(patcher.stop)
        sleep = mock.patch.object(NEWS.time, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def test_requests_after_the_time_budget_are_skipped_and_recorded(self):
        self.assertFalse(self.time_budget.exceeded())  # 예산을 지정하지 않으면 제한 없음
        self.time_budget.start(-1)
        articles = [{"google_url": "https://news.google.com/articles/1", "url_status": "미복원"}]
        with mock.patch.object(NEWS.urllib.request, "urlopen") as urlopen:
            with self.assertRaises(TimeoutError):
                NEWS.google_urlopen(self.REQUEST, timeout=5)
            self.assertEqual(0, NEWS.resolve_article_urls(articles))
        urlopen.assert_not_called()
        self.assertTrue(self.time_budget.skipped)

    def test_dns_failure_waits_for_the_network_and_retries(self):
        lookups = [OSError("offline"), OSError("offline"), [("resolved",)]]
        with (mock.patch.object(NEWS.urllib.request, "urlopen", side_effect=[self.DNS_FAILURE, io.BytesIO(b"ok")]) as urlopen,
              mock.patch.object(NEWS.socket, "getaddrinfo", side_effect=lookups) as lookup):
            with NEWS.google_urlopen(self.REQUEST, timeout=5) as response:
                self.assertEqual(b"ok", response.read())
        self.assertEqual(2, urlopen.call_count)
        self.assertEqual([mock.call("news.google.com", 443)] * 3, lookup.call_args_list)
        self.assertEqual([mock.call(5), mock.call(5)], self.sleep.call_args_list)
        self.assertEqual(0, self.network.budget)

    def test_network_that_stays_down_fails_once_the_wait_budget_is_spent(self):
        with (mock.patch.object(NEWS.urllib.request, "urlopen", side_effect=self.DNS_FAILURE) as urlopen,
              mock.patch.object(NEWS.socket, "getaddrinfo", side_effect=OSError("offline"))):
            for expected_waits in (2, 0):  # 두 번째 요청부터는 기다리지 않는다
                self.sleep.reset_mock()
                with self.assertRaises(urllib.error.URLError):
                    NEWS.google_urlopen(self.REQUEST, timeout=5)
                self.assertEqual(expected_waits, self.sleep.call_count)
        self.assertEqual(2, urlopen.call_count)

    def test_other_connection_errors_are_not_retried(self):
        refused = urllib.error.URLError(ConnectionRefusedError("refused"))
        with (mock.patch.object(NEWS.urllib.request, "urlopen", side_effect=refused) as urlopen,
              mock.patch.object(NEWS.socket, "getaddrinfo") as lookup):
            with self.assertRaises(urllib.error.URLError):
                NEWS.google_urlopen(self.REQUEST, timeout=5)
        self.assertEqual(1, urlopen.call_count)
        lookup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
