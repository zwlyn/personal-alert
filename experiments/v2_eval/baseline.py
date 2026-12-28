"""Read-only historical snapshot audit. Does not assume notified=delivered."""
import collections
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

def read(name):
    return [json.loads(line) for line in (ROOT/'data/history'/f'{name}.jsonl').read_text(encoding='utf-8').splitlines() if line]

def audit():
    items = read('items')
    alerts = [a for a in read('alerts') if a['source'] != 'daily_brief']
    by_id = {a['id']: a for a in alerts}
    pairs = [(a, by_id[a['duplicate_of']]) for a in alerts if a['duplicate_of'] in by_id]
    high = [a for a in alerts if a['level'] >= 60]
    eligible = [a for a in high if not a['duplicate_of']]
    return {
        'period': [min(i['fetched_at'] for i in items), max(i['fetched_at'] for i in items)],
        'items': len(items),
        'news_alert_records': len(alerts),
        'source_distribution': dict(collections.Counter(i['source'] for i in items)),
        'social_trending_items': sum(i['source'] in {'hot_boards','weibo_hot'} for i in items),
        'title_only_or_no_summary': sum(not i['summary'] or i['summary']==i['title'] for i in items),
        'missing_published': sum(not i['published'] for i in items),
        'duplicate_links': len(pairs),
        'duplicate_links_to_later_created_representative': sum(a['created_at']<b['created_at'] for a,b in pairs),
        'duplicate_links_to_another_duplicate': sum(bool(b['duplicate_of']) for a,b in pairs),
        'cross_category_links': sum(a['category']!=b['category'] for a,b in pairs),
        'high_score':len(high),
        'high_score_duplicate':sum(bool(a['duplicate_of']) for a in high),
        'high_score_final_representatives':len(eligible),
        'high_score_final_representative_titles':[a['title'] for a in eligible],
    }

if __name__=='__main__':
    print(json.dumps(audit(), ensure_ascii=False, indent=2))
