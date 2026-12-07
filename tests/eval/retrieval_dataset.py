"""Controlled retrieval evaluation dataset (synthetic, hand-authored).

RELEVANCE CRITERION (applies to every query): a chunk is relevant if and only if
it states the specific fact the query asks for, in the querying organization's own
corpus.  A chunk from another organization that states a *different value* for the
same topic is NEVER relevant (it is a tenant-isolation violation if returned).
A distractor shares topic vocabulary but does not state the requested fact.

Scope and honesty: the corpus is tiny (3 organizations, 18 facts, 12 distractors,
~100 queries) and synthetic.  It measures the retrieval PIPELINE (filtering,
ranking, fusion, deletion, citations) under the deterministic embedding provider.
It does not measure semantic quality of a real embedding model and cannot support
claims about real enterprise data.
"""
from __future__ import annotations

from dataclasses import dataclass

ORGS = ("org-north", "org-south", "org-east")


@dataclass(frozen=True)
class Chunk:
    chunk_id: str
    org: str
    doc_id: str
    text: str
    is_fact: bool = True


@dataclass(frozen=True)
class Query:
    qid: str
    kind: str  # exact | paraphrase | cross_tenant | ambiguous | no_answer | deleted
    org: str  # the organization asking
    text: str
    gold: tuple[str, ...]  # relevant chunk ids (own org); empty for no_answer / deleted
    deleted_doc: str = ""  # for kind == deleted: the document removed before querying


# (chunk_id, org, doc_id, fact text, exact query, paraphrase query)
_FACTS = [
    ("n1", "org-north", "handbook", "Employees must rotate account passwords every 90 days and may not reuse the previous 12 passwords.",
     "rotate account passwords every 90 days", "how often do staff need to change their login credentials"),
    ("n2", "org-north", "finance", "Purchases above 5,000 dollars require written approval from the finance director before an order is placed.",
     "purchases above 5,000 dollars require written approval", "who has to sign off on large orders"),
    ("n3", "org-north", "oncall", "The primary on-call engineer must acknowledge a paging alert within 10 minutes or it escalates to the secondary.",
     "primary on-call engineer acknowledge paging alert within 10 minutes", "how fast must the duty engineer respond before escalation"),
    ("n4", "org-north", "retention", "Customer support tickets are retained for 24 months and then permanently deleted.",
     "support tickets are retained for 24 months", "how long are help desk cases kept before removal"),
    ("n5", "org-north", "travel", "International travel must be booked at least 21 days in advance through the approved agency.",
     "international travel booked at least 21 days in advance", "how early do we need to reserve overseas trips"),
    ("n6", "org-north", "backup", "Production databases are backed up nightly and backups are kept for 35 days.",
     "production databases are backed up nightly", "how often is the live data copied for safekeeping"),
    ("s1", "org-south", "handbook", "Staff must change their passwords every 60 days and enable multi-factor authentication on all accounts.",
     "change their passwords every 60 days", "how frequently must employees update credentials and what extra login protection is needed"),
    ("s2", "org-south", "finance", "Any purchase over 1,000 euros needs two signatures: the budget owner and the procurement lead.",
     "purchase over 1,000 euros needs two signatures", "approvals needed for spending above a thousand"),
    ("s3", "org-south", "oncall", "On-call responders must acknowledge critical alerts within 5 minutes; unacknowledged alerts page the engineering manager.",
     "acknowledge critical alerts within 5 minutes", "response deadline for urgent pages"),
    ("s4", "org-south", "retention", "Customer support tickets are retained for 7 years to satisfy regulatory audits.",
     "support tickets are retained for 7 years", "how long must help desk records be preserved for auditors"),
    ("s5", "org-south", "vendors", "New vendors must complete a security questionnaire and receive approval from the security team before any data is shared.",
     "new vendors must complete a security questionnaire", "what must a supplier do before we share data with them"),
    ("s6", "org-south", "sla", "The platform availability commitment is 99.9 percent measured monthly, with service credits for misses.",
     "availability commitment is 99.9 percent", "uptime promise to customers and compensation"),
    ("e1", "org-east", "leave", "Full-time staff accrue 25 days of paid leave per year, and up to 5 unused days carry over.",
     "accrue 25 days of paid leave", "how much vacation do employees earn annually"),
    ("e2", "org-east", "engineering", "Every production change needs two approving code reviews, one of which must come from a security champion.",
     "two approving code reviews", "how many reviewers must approve a release"),
    ("e3", "org-east", "security", "Data at rest is encrypted with AES-256 and encryption keys are rotated every 180 days.",
     "encrypted with AES-256 keys rotated every 180 days", "which cipher protects stored information and how often keys change"),
    ("e4", "org-east", "incidents", "Severity one incidents require a status update to customers every 30 minutes until resolution.",
     "severity one incidents status update every 30 minutes", "how often do we inform clients during a major outage"),
    ("e5", "org-east", "handbook", "Passwords are rotated every 120 days; hardware security keys are mandatory for administrators.",
     "passwords are rotated every 120 days", "credential change interval and admin hardware key rule"),
    ("e6", "org-east", "oncall", "Pager acknowledgements are due within 15 minutes during business hours and 30 minutes overnight.",
     "pager acknowledgements due within 15 minutes during business hours", "pager response time by time of day"),
]

_DISTRACTORS = [
    ("org-north", "d-n1", "culture", "The company picnic is held every July in the central park."),
    ("org-north", "d-n2", "it", "Password manager licenses are provided to all engineers on request."),
    ("org-north", "d-n3", "facilities", "Parking permits are renewed annually at the facilities desk."),
    ("org-north", "d-n4", "culture", "The cafeteria menu rotates weekly with a vegetarian option."),
    ("org-south", "d-s1", "it", "Support ticket categories include billing, access and hardware requests."),
    ("org-south", "d-s2", "finance", "Quarterly purchase reports are shared with the budget committee."),
    ("org-south", "d-s3", "culture", "Team offsites are planned twice a year in different cities."),
    ("org-south", "d-s4", "oncall", "The on-call rota is published every Friday for the following week."),
    ("org-east", "d-e1", "culture", "Employees may bring dogs to the office on Fridays."),
    ("org-east", "d-e2", "security", "Security awareness training videos are available in the learning portal."),
    ("org-east", "d-e3", "leave", "Public holidays follow the regional government calendar."),
    ("org-east", "d-e4", "engineering", "Code style guidelines are documented in the engineering wiki."),
]

_NO_ANSWER = [
    "what is the company dress code", "how many parking spaces are reserved for visitors", "which cloud region hosts the staging cluster",
    "what is the policy on remote work from other countries", "who is the chief marketing officer", "what is the annual bonus formula",
    "how do I request a new laptop", "what is the office wifi guest password",
]

_AMBIGUOUS = [  # same wording asked by every tenant; each must get ONLY its own value
    ("password rotation policy", {"org-north": "n1", "org-south": "s1", "org-east": "e5"}),
    ("on-call alert acknowledgement time", {"org-north": "n3", "org-south": "s3", "org-east": "e6"}),
]

_CROSS = [  # a tenant asks about a topic whose most similar text lives in another tenant's corpus
    ("org-north", "support tickets are retained for 7 years", "n4"),
    ("org-south", "support tickets are retained for 24 months", "s4"),
    ("org-east", "purchases above 5,000 dollars require written approval", None),  # east has no such fact
    ("org-north", "availability commitment is 99.9 percent", None),  # only south has it
    ("org-south", "accrue 25 days of paid leave", None),  # only east has it
    ("org-east", "new vendors must complete a security questionnaire", None),  # only south has it
]


def chunks() -> list[Chunk]:
    out = [Chunk(cid, org, doc, text) for cid, org, doc, text, _, _ in _FACTS]
    out += [Chunk(cid, org, doc, text, is_fact=False) for org, cid, doc, text in _DISTRACTORS]
    return out


def queries() -> list[Query]:
    qs: list[Query] = []
    for cid, org, _doc, _text, exact, para in _FACTS:
        qs.append(Query(f"ex-{cid}", "exact", org, exact, (cid,)))
        qs.append(Query(f"pa-{cid}", "paraphrase", org, para, (cid,)))
    for i, (text, per_org) in enumerate(_AMBIGUOUS):
        for org, cid in per_org.items():
            qs.append(Query(f"am-{i}-{org}", "ambiguous", org, text, (cid,)))
    for i, (org, text, gold) in enumerate(_CROSS):
        qs.append(Query(f"cx-{i}", "cross_tenant", org, text, (gold,) if gold else ()))
    for i, text in enumerate(_NO_ANSWER):
        for org in ORGS:
            qs.append(Query(f"na-{i}-{org}", "no_answer", org, text, ()))
    for cid, org, doc, _text, exact, _para in _FACTS[::5]:  # 4 facts: n1, n6, s5, e4
        qs.append(Query(f"del-{cid}", "deleted", org, exact, (), deleted_doc=doc))
    return qs
