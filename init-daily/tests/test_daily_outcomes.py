"""Daily outcomes across fresh runners, quiet dates, and unfamiliar headlines."""
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from email.utils import format_datetime
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import httpx

from init_daily.collect import CollectionError
from init_daily.config import load_settings
from init_daily.editorial import assess, review_eligible
from init_daily.history import History, HistoryError
from init_daily.models import Article, Story
from init_daily.pipeline import run_pipeline
from init_daily.processing import validate_response
from init_daily.ranking import fallback, shortlist
from init_daily.verification import current_excerpt, verify_selected

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 29, 1, 5, tzinfo=timezone.utc)
WEBHOOK = "https://discord.com/api/webhooks/123456789/fake-test-token"


def feed(articles):
    entries = ''.join(
        f'<item><title>{a.title}</title><link>{a.url}</link><description>{a.excerpt}</description>'
        f'<pubDate>{format_datetime(a.published_at)}</pubDate></item>' for a in articles)
    if not entries:
        entries = '<item><title>An old model launch</title><link>https://techcrunch.com/old-model-launch</link><description>An old model launch remains in the valid feed but is outside the selection window.</description><pubDate>Mon, 01 Jun 2026 12:00:00 GMT</pubDate></item>'
    return ('<rss version="2.0"><channel><title>Test publisher</title>' + entries + '</channel></rss>').encode()


def page(article):
    return (f'<head><meta property="article:published_time" content="{article.published_at.isoformat()}"></head>'
            f'<main><h1>{article.title}</h1><div class="entry-content"><p>{article.excerpt}</p></div></main>').encode()


class DailyOutcomeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        base = load_settings(ROOT / 'config.toml')
        self.source = next(s for s in base.sources if s.id == 'techcrunch-ai')
        self.settings = replace(base, sources=(self.source,), retries=0, history_path=self.root/'history.json', output_dir=self.root/'output')

    def article(self, title="OpenAI introduces a new AI capability", *, now=NOW, excerpt="OpenAI introduces a new capability that supports complex coding tasks for small development teams."):
        return Article(title, "https://techcrunch.com/2026/11/29/"+title.lower().replace(' ', '-'), excerpt, now,
                       self.source.id, self.source.name, 1, source_tier='reporting', company='openai')

    def test_news_then_quiet_day_then_new_news_with_fresh_history_instances(self):
        first = self.article()
        newest = self.article("OpenAI introduces a different new AI model", now=NOW+timedelta(days=2))
        current = [first]
        posts = []
        def handler(request):
            if request.method == 'POST':
                self.assertEqual(request.url.host, 'discord.com')
                pending = History(self.settings.history_path).pending
                self.assertEqual(len(pending), 1)  # Reservation is durable before POST, including quiet dates.
                posts.append(json.loads(request.content))
                return httpx.Response(200, json={'id':str(123456789+len(posts))})
            if str(request.url) == self.source.url:
                return httpx.Response(200, content=feed(current))
            return httpx.Response(200, content=page(next(a for a in current if a.url == str(request.url))))
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            for day, expected in ((0,'news'), (1,'no_update'), (2,'news')):
                current = [first, newest] if day == 2 else [first]
                now = NOW+timedelta(days=day)
                result = run_pipeline(self.settings, History(self.settings.history_path), client, now, send=True, webhook=WEBHOOK)
                self.assertEqual((result['status'],result['briefing_type']), ('published',expected))
                repeated = run_pipeline(self.settings, History(self.settings.history_path), client, now, send=True, webhook=WEBHOOK)
                self.assertEqual(repeated['status'],'already_published')
        self.assertEqual(len(posts),3)
        self.assertIn('No new qualifying updates', posts[1]['embeds'][0]['title'])
        ledger = History(self.settings.history_path)
        self.assertFalse(ledger.pending)
        self.assertEqual(ledger.data['publications'][1]['stories'], [])
        self.assertEqual(len(ledger.previous_stories()),2)

    def test_quiet_checkin_waits_until_target_before_reserving_and_posting(self):
        posts = []
        def waiting(seconds):
            self.assertEqual(seconds,600)
            self.assertFalse(self.settings.history_path.exists())
        def handler(request):
            if request.method == 'POST':
                self.assertEqual(sleeper.call_count,1)
                posts.append(request)
                return httpx.Response(200,json={'id':'123456789'})
            return httpx.Response(200,content=feed([]))
        with httpx.Client(transport=httpx.MockTransport(handler)) as client, \
             patch('init_daily.pipeline.datetime') as clock, patch('init_daily.pipeline.sleep',side_effect=waiting) as sleeper:
            clock.combine.side_effect=datetime.combine
            clock.now.return_value=NOW
            result=run_pipeline(self.settings,History(self.settings.history_path),client,NOW,
                                send=True,webhook=WEBHOOK,publish_at=time(9,15))
        self.assertEqual(result['status'],'published')
        self.assertEqual(len(posts),1)

    def test_quiet_preview_has_no_external_post_or_history_write(self):
        def handler(request):
            self.assertEqual(request.method,'GET')
            return httpx.Response(200,content=feed([]))
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result=run_pipeline(self.settings,History(self.settings.history_path),client,NOW,api_key='fake-key')
        self.assertEqual((result['status'],result['briefing_type'],result['stories']),('preview','no_update',0))
        self.assertNotIn('processing',result)  # No paid call for empty collection.
        self.assertFalse(self.settings.history_path.exists())
        payload=json.loads((self.settings.output_dir/'discord.json').read_text(encoding='utf-8'))
        self.assertEqual(payload['allowed_mentions'],{'parse':[]})

    def test_quiet_checkin_can_be_disabled(self):
        with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=feed([])))) as client:
            result=run_pipeline(replace(self.settings,publish_quiet_day_status=False),History(self.settings.history_path),client,NOW)
        self.assertEqual(result['status'],'insufficient_news')
        self.assertIsNone(json.loads((self.settings.output_dir/'discord.json').read_text(encoding='utf-8')))

    def test_partial_coverage_is_disclosed_and_total_collection_failure_is_not_quiet(self):
        second=replace(self.source,id='second',url='https://techcrunch.com/second-feed/')
        settings=replace(self.settings,sources=(self.source,second))
        def handler(request):
            return httpx.Response(200,content=feed([])) if str(request.url)==self.source.url else httpx.Response(503)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result=run_pipeline(settings,History(settings.history_path),client,NOW)
        self.assertEqual(result['source_health'],{'total':2,'successful':1,'failed':1})
        self.assertIn('coverage is incomplete',(settings.output_dir/'briefing.md').read_text(encoding='utf-8'))
        with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(503))) as client:
            with self.assertRaises(CollectionError):
                run_pipeline(settings,History(settings.history_path),client,NOW)

    def test_verification_failure_cannot_be_disguised_as_a_quiet_day(self):
        article=self.article()
        def handler(request):
            self.assertEqual(request.method,'GET')
            return httpx.Response(200,content=feed([article])) if str(request.url)==self.source.url else httpx.Response(403)
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result=run_pipeline(self.settings,History(self.settings.history_path),client,NOW)
        self.assertEqual(result['status'],'insufficient_verified_news')
        self.assertNotIn('briefing_type',result)
        self.assertIsNone(json.loads((self.settings.output_dir/'discord.json').read_text(encoding='utf-8')))
        self.assertFalse(self.settings.history_path.exists())

    def test_pending_quiet_publication_blocks_duplicate_send_after_restart(self):
        history=History(self.settings.history_path)
        history.reserve('2026-11-29',[],{})
        with httpx.Client(transport=httpx.MockTransport(lambda r:self.fail('An unresolved send was retried'))) as client:
            with self.assertRaises(HistoryError):
                run_pipeline(self.settings,History(self.settings.history_path),client,NOW,send=True,webhook=WEBHOOK)

    def test_legal_and_privacy_developments_qualify_without_launch_keywords(self):
        suit=self.article('OpenAI countersuit accuses Apple of pressuring vendors',excerpt='The companies dispute supplier agreements and hiring practices.')
        privacy=replace(self.article('State AGs try to stop Character.AI from selling users’ chats'),company='')
        for article in (suit,privacy):
            self.assertGreaterEqual(assess(article,NOW).score,self.settings.min_score)
            self.assertEqual(shortlist([article],[],self.settings,NOW),[article])
        unrelated=replace(suit,title='Apple sues supplier over unrelated phone components',company='apple',excerpt='A dispute about phone components.')
        self.assertEqual(shortlist([unrelated],[],self.settings,NOW),[])

    def test_review_pool_is_bounded_and_excludes_research_and_filler(self):
        reviews=[self.article(title,excerpt='The company revised commercial arrangements for its enterprise customers.') for title in (
            'OpenAI revises enterprise licensing terms', 'OpenAI changes customer data retention',
            'OpenAI alters account migration requirements', 'OpenAI adjusts commercial contract conditions',
            'OpenAI reorganizes global hardware operations', 'OpenAI revisits developer revenue arrangements')]
        filler=[self.article('OpenAI interview about personal creativity'),
                replace(self.article('OpenAI incremental benchmark paper'),source_tier='research'),
                self.article('OpenAI tutorial: how to build a chatbot')]
        audit={}
        selected=shortlist(reviews+filler,[],self.settings,NOW,audit=audit)
        self.assertEqual(len(selected),4)
        self.assertEqual(audit['counts']['shortlisted_for_review'],4)
        self.assertTrue(all(review_eligible(a,NOW) for a in selected))
        self.assertEqual(fallback(selected,self.settings,NOW),[])

    def test_only_explicit_ai_choice_can_publish_a_review_candidate(self):
        article=self.article('OpenAI changes enterprise licensing terms',excerpt='OpenAI revised enterprise licensing terms while preserving customers’ existing agreements.')
        self.assertLess(assess(article,NOW).score,self.settings.min_score)
        self.assertEqual(shortlist([article],[],self.settings,NOW),[article])
        for mode,expected in (('deepseek',1),('fallback',0)):
            story=Story(article,article.excerpt,'Consider the implications.','strategy',mode)
            with httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(200,content=page(article)))) as client:
                stories,_=verify_selected([story],self.settings,client,NOW)
            self.assertEqual(len(stories),expected)

    def test_review_only_pipeline_calls_ai_once_and_keeps_body_grounding(self):
        article=self.article('OpenAI changes enterprise licensing terms',excerpt='OpenAI revised enterprise licensing terms while preserving customers’ existing agreements.')
        ai_calls=[]
        def handler(request):
            if request.url.host=='api.deepseek.com':
                ai_calls.append(request)
                data=json.loads(request.content)
                self.assertEqual(len(json.loads(data['messages'][1]['content'])['records']),1)
                return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':json.dumps({'stories':[{'id':article.id}]})}}]})
            self.assertEqual(request.method,'GET')
            return httpx.Response(200,content=feed([article]) if str(request.url)==self.source.url else page(article))
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result=run_pipeline(self.settings,History(self.settings.history_path),client,NOW,api_key='fake-key')
        self.assertEqual((result['status'],result['briefing_type'],result['stories']),('preview','news',1))
        self.assertEqual(len(ai_calls),1)
        self.assertTrue(result['verification']['stories'][0]['ai_editorial_review'])
        self.assertFalse(self.settings.history_path.exists())

    def test_ai_declining_review_only_news_produces_quiet_preview(self):
        article=self.article('OpenAI changes enterprise licensing terms',excerpt='The company revised commercial arrangements for its enterprise customers.')
        def handler(request):
            if request.url.host=='api.deepseek.com':
                return httpx.Response(200,json={'choices':[{'finish_reason':'stop','message':{'content':'{"stories":[]}'}}]})
            return httpx.Response(200,content=feed([article]))
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result=run_pipeline(self.settings,History(self.settings.history_path),client,NOW,api_key='fake-key')
        self.assertEqual(result['briefing_type'],'no_update')
        self.assertTrue(result['processing']['validation']['no_significant_news'])

    def test_ai_outage_with_only_review_candidates_is_not_a_quiet_day(self):
        article=self.article('OpenAI changes enterprise licensing terms',excerpt='The company revised commercial arrangements for its enterprise customers.')
        def handler(request):
            return httpx.Response(401,json={'error':{'code':'invalid_api_key'}}) if request.url.host=='api.deepseek.com' else httpx.Response(200,content=feed([article]))
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            result=run_pipeline(self.settings,History(self.settings.history_path),client,NOW,api_key='fake-key')
        self.assertEqual(result['status'],'processing_unavailable')
        self.assertNotIn('briefing_type',result)
        self.assertFalse(self.settings.history_path.exists())

    def test_policy_repair_does_not_promote_unselected_review_candidates(self):
        first=self.article()
        second=self.article('OpenAI introduces another new AI capability')
        review=self.article('OpenAI changes enterprise licensing terms',excerpt='The company revised commercial arrangements for its enterprise customers.')
        review=replace(review,source_id='ars-ai',source_name='Ars Technica AI')
        settings=replace(self.settings,max_per_source=1)
        diagnostics={}
        stories=validate_response(json.dumps({'stories':[{'id':first.id},{'id':second.id}]}),
                                  [first,second,review],settings,NOW,diagnostics)
        self.assertEqual([s.article.id for s in stories],[first.id])
        self.assertEqual(diagnostics['rule_based_additions'],0)

    def test_legal_summary_prefers_current_procedural_step_over_old_partnership(self):
        article=self.article('OpenAI new countersuit accuses Apple of pressuring vendors')
        story=Story(article,article.excerpt,'Consider the implications.','strategy','deepseek')
        current='OpenAI has fired back with a countersuit of its own.'
        blocks=['After Apple sued OpenAI this summer over allegations that the AI company had stolen trade secrets, '+current,
                'The suit also accuses Apple of stealing proprietary trade secrets.',
                'The lawsuits mark a dramatic souring between companies that partnered in 2024 to integrate ChatGPT with Siri.']
        summary,quotes,_=current_excerpt(story,blocks)
        self.assertEqual(summary,current)
        self.assertEqual(quotes,[current])
        self.assertNotIn('2024',summary)


if __name__=='__main__':
    unittest.main()
