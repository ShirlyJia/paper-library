"""The cloud edition is the same reviewed paper list as in the local renderer."""
import hashlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import cloud_daily as cloud


class CloudEditionTest(unittest.TestCase):
    def setUp(self):
        self.day='2026-12-30'
        self.paper={'id':'a','url':'https://example.org/a','addedAt':self.day,'status':'published'}
        self.rows={'included':[{'paper':self.paper}],'corrected':[]}
        self.catalog={'papers':[self.paper]}
        self.md=('# 结构化数据研究小报｜2026-12-30\n\n## 今日看点\n\n**更强的基线缩小了差距**\n\n'
                 '## 按方向浏览\n\n### [方向](https://shirlyjia.github.io/paper-library/?category=1&sort=added)\n'
                 '- 发现。 用途。 [原文](https://example.org/a)')

    def test_issue_and_integrity(self):
        result=cloud.issue(self.md,self.day,self.rows,self.catalog)
        self.assertEqual(result['ids'],['a'])
        self.assertEqual(hashlib.sha256(result['body'].encode()).hexdigest(),result['sha256'])
        self.assertEqual(cloud.delivery.with_site_link(self.md),result['body'])

    def test_no_partial_private_or_question_title(self):
        for md in [self.md.replace('差距','差距？'),self.md.replace('a)','b)'),self.md+'\nfile:///invalid']:
            with self.assertRaises(ValueError):
                cloud.issue(md,self.day,self.rows,self.catalog)
        self.catalog['papers'].append({**self.paper,'id':'b'})
        with self.assertRaises(ValueError):
            cloud.issue(self.md,self.day,self.rows,self.catalog)

    def test_no_unapproved_or_stale_submissions(self):
        for bad in [{}, {'date':self.day,'ready':False},{'date':'2026-12-29','ready':True},
                    {'date':self.day,'ready':True,'withdrawn':[{'id':'a'}]}]:
            with self.assertRaises(ValueError):
                cloud.validate_bundle(bad,self.day)
        self.assertEqual(cloud.validate_bundle({'date':self.day,'ready':True},self.day),[])

    def test_resume_does_not_claim_failed_channels(self):
        report=cloud.summary({'runs':[{'source':'a','channel':'fulltext','status':'failed','nextCursor':'r','error':'private'}]})
        info=cloud.daily.channel_status({'groups':[{'channels':['fulltext','arxiv']}]},[report])
        self.assertEqual(report['runs'][0]['nextCursor'],'r')
        self.assertNotIn('error',report['runs'][0])
        self.assertEqual([v['status'] for v in info.values()],['incomplete','incomplete'])
