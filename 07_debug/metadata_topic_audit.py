"""Read-only v1/v2 assignment coverage comparison, no API requests.

Run from project root: python 07_debug/metadata_topic_audit.py /path/to/notice_registry.sqlite3
"""
import argparse
import collections
import json
import sqlite3
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"04_search"))
from notice_metadata import field_topic, fact_topics
def audit(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True)
    conn.row_factory=sqlite3.Row
    with conn:
        rows=[dict(r) for r in conn.execute("SELECT field_name,raw_value,subject,condition_text FROM pdf_fact WHERE confidence_status='explicit'")]
    conn.close()
    old={i for i,r in enumerate(rows) if field_topic(r["field_name"])}
    tags=[fact_topics(r) for r in rows]
    new={i for i,t in enumerate(tags) if t}
    n=len(rows)
    return {"explicit_fact_rows":n,"v1_classified":len(old),"v2_classified":len(new),
            "v1_unclassified":n-len(old),"v2_unclassified":n-len(new),
            "v1_unclassified_pct":round(100*(n-len(old))/n,4) if n else None,
            "v2_unclassified_pct":round(100*(n-len(new))/n,4) if n else None,
            "newly_classified":len(new-old),"lost_classification":len(old-new),
            "multi_topic_rows":sum(len(t)>1 for t in tags),
            "unclassified_fields":dict(collections.Counter(rows[i]["field_name"] for i,t in enumerate(tags) if not t)),
            "topic_assignments":dict(collections.Counter(k for t in tags for k in t)),
            "warning":"Classification coverage, not extraction or answer accuracy. No operational database mutation."}
if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db")
    args=parser.parse_args()
    print(json.dumps(audit(args.db),ensure_ascii=False,indent=2))
