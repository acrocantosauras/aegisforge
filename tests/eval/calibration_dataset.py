"""Calibration dataset for retrieval thresholds.

SEPARATE from tests/eval/retrieval_dataset.py on purpose: different organizations,
different topics, different wording, authored independently.  Thresholds are chosen
on THIS set and then scored once on the evaluation set; the evaluation set is never
used to pick or adjust a threshold.

Same relevance criterion as the evaluation set: a chunk is relevant iff it states
the specific fact the query asks for, in the asking organization's own corpus.
"""
from __future__ import annotations

from tests.eval.retrieval_dataset import Chunk, Query

ORGS = ("org-alpha", "org-beta")

# (chunk_id, org, doc, text, exact query, paraphrase query)
_FACTS = [
    ("a1", "org-alpha", "lab", "Laboratory staff must wear protective goggles at all times when handling corrosive chemicals.",
     "wear protective goggles when handling corrosive chemicals", "what eye protection is needed around dangerous liquids"),
    ("a2", "org-alpha", "shipping", "Outbound parcels heavier than 20 kilograms are shipped by freight and need a pallet label.",
     "parcels heavier than 20 kilograms shipped by freight", "how are very heavy packages sent out"),
    ("a3", "org-alpha", "hr", "New hires complete a three month probation period before their contract becomes permanent.",
     "three month probation period before contract becomes permanent", "how long until a new employee gets a permanent contract"),
    ("a4", "org-alpha", "quality", "Every manufactured batch is sampled and inspected by the quality team before release.",
     "manufactured batch sampled and inspected by the quality team", "who checks products before they leave the factory"),
    ("a5", "org-alpha", "it", "Laptops are replaced every four years and old devices are wiped before disposal.",
     "laptops are replaced every four years", "how often does the company renew employee computers"),
    ("a6", "org-alpha", "safety", "Fire drills are held twice a year and every employee must report to the assembly point.",
     "fire drills held twice a year assembly point", "how many times a year do we practice evacuations"),
    ("b1", "org-beta", "billing", "Invoices are payable within 45 days and late payments incur a two percent monthly fee.",
     "invoices payable within 45 days late payments two percent monthly fee", "when must customers pay their bills and what is the penalty"),
    ("b2", "org-beta", "support", "Premium customers receive a dedicated account manager and a four hour response guarantee.",
     "premium customers dedicated account manager four hour response guarantee", "what extra help do top tier clients get"),
    ("b3", "org-beta", "privacy", "Personal data deletion requests are completed within 30 days of verification.",
     "personal data deletion requests completed within 30 days", "how quickly are erasure requests handled"),
    ("b4", "org-beta", "hiring", "Candidates complete a technical interview and a culture interview before an offer is made.",
     "candidates complete a technical interview and a culture interview", "what interviews happen before a job offer"),
    ("b5", "org-beta", "releases", "Software releases are deployed on Tuesdays and rolled back if error rates double.",
     "software releases deployed on tuesdays rolled back if error rates double", "which day do deployments happen and when are they reverted"),
    ("b6", "org-beta", "travel", "Rental cars are limited to the compact class unless a manager approves an upgrade.",
     "rental cars limited to the compact class", "what size vehicle may travellers hire by default"),
]

_DISTRACTORS = [
    ("org-alpha", "d-a1", "culture", "The annual company retreat takes place in the mountains every autumn."),
    ("org-alpha", "d-a2", "lab", "Laboratory equipment is cleaned and calibrated by the maintenance crew."),
    ("org-alpha", "d-a3", "hr", "Employee birthdays are celebrated with a small team lunch each month."),
    ("org-beta", "d-b1", "billing", "Customer invoices are emailed from the finance mailbox on the first of the month."),
    ("org-beta", "d-b2", "support", "Support agents use a shared ticketing tool with saved reply templates."),
    ("org-beta", "d-b3", "releases", "Release notes are published on the internal wiki after each deployment."),
]

_NO_ANSWER = [
    "what is the cafeteria opening time", "who designed the company logo", "how many floors does the headquarters have",
    "what is the policy on pets in the office", "which charity does the company sponsor", "what is the guest parking fee",
    "when is the next all hands meeting", "how do I book a meeting room", "what language is the internal wiki written in",
    "who is the head of facilities",
]


def chunks() -> list[Chunk]:
    out = [Chunk(cid, org, doc, text) for cid, org, doc, text, _, _ in _FACTS]
    out += [Chunk(cid, org, doc, text, is_fact=False) for org, cid, doc, text in _DISTRACTORS]
    return out


def queries() -> list[Query]:
    qs: list[Query] = []
    for cid, org, _d, _t, exact, para in _FACTS:
        qs.append(Query(f"cal-ex-{cid}", "exact", org, exact, (cid,)))
        qs.append(Query(f"cal-pa-{cid}", "paraphrase", org, para, (cid,)))
    for i, text in enumerate(_NO_ANSWER):
        for org in ORGS:
            qs.append(Query(f"cal-na-{i}-{org}", "no_answer", org, text, ()))
    return qs
