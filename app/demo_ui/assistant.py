"""The assistant page: ask anything about the project, or describe a made-up company in words.

A language model on a free tier (Groq) sorts each message. A question about the project is
answered from fixed facts and the group-level tables in demo_data. A company described in words
is turned into the inputs of the "Try it yourself" form, scored by the real model, and explained.
A question about a real, named company is declined: the demo has no data on single companies.
The question text is never stored; the log keeps only a hash, the length and the outcome.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
from datetime import UTC, datetime

import httpx
import pandas as pd
import streamlit as st

from demo_ui import data
from demo_ui.texts import fmt_decimal, fmt_number, fmt_percent, text
from foretaksrisiko.demo.synthetic import (
    INPUT_FIELDS,
    Inputs,
    build_features,
    drivers,
    percentile_of,
    score,
)
from foretaksrisiko.figures.labels import Labels

log = logging.getLogger("foretaksrisiko.assistant")

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
# Two free models with their own quotas. When the first is used up for the day, the second
# answers. Both are on the free tier, so this never leads to a paid option.
MODELS = ("openai/gpt-oss-120b", "qwen/qwen3.8-27b")
MAX_CHARS = 600
SESSION_LIMIT = 20
DAILY_LIMIT = int(os.environ.get("ASSISTANT_DAILY_LIMIT", "300"))
HISTORY_TURNS = 4
RETRY_SECONDS = 8
MAX_RETRY_SECONDS = 20

FACTS = {
    "en": """\
Project: foretaksrisiko, made by Reza Azad Gholami, source code at
github.com/eigenreza/foretaksrisiko. Research and demonstration only.
It finds statistically unusual patterns among Norwegian limited companies (AS and ASA) from open
data: the Brønnøysund registers (Enhetsregisteret, Regnskapsregisteret) and Statistics Norway code
lists. About 412,000 companies qualify. No personal data is kept; roles are turned into counts.
No results for single real companies are published, and no real company can be looked up.
Two questions are answered: (1) how unusual a company is compared with similar companies in the
same industry and size band (the anomaly score; three versions trained without labels: rule
baseline, Isolation Forest, robust Mahalanobis distance); (2) the probability of a registered
outcome (bankruptcy, forced liquidation or forced dissolution) within six months
(gradient-boosted trees; the probabilities are calibrated with isotonic regression on the
validation split, and every result below is measured on the test split, which the model never
saw during training or calibration). A high score never means a
company did anything wrong.
Results on the test split (82,141 companies, 462 outcomes, base rate 0.56 percent): calibrated
probability PR-AUC 0.47 (0.42 to 0.51), precision 0.32 and lift 57 among the top 1 percent,
ROC-AUC 0.95, Brier score 0.0038 (low partly because outcomes are rare). The number 0.47 is the
average precision (PR-AUC), not the precision. The anomaly scores have only a weak link to the
outcome, much weaker than the probability: PR-AUC 0.007 to 0.009, just above the base rate of
0.0056 (0.56 percent). Compare the two only on the same measure, PR-AUC: 0.47 against 0.007
to 0.009.
Isolation Forest is the only one with a clear lift among the top 1 percent, about 3 times the
base rate (3.2). The rank correlation between the probability and each anomaly score is
slightly negative, minus 0.09 to minus 0.22, and the overlap among the top 1 percent is 1 to 2
percent (6 to 7 percent among the top 5 percent), little more than chance. So the anomaly score
and the probability are only weakly related: unusual is not the same as likely to fail.
The data are open register data from the Brønnøysund Register Centre with personal data
removed; never call them anonymised registers.
Accounts features carry most of the signal; without them PR-AUC falls to 0.15. Register and role
features alone give 0.12. Network and text features add nothing measurable. Much of the signal
comes from missing or old accounts, which is how many companies end in forced dissolution.
Strongest drivers: how old the latest accounts are, number of known account years, industry,
days from the end of the accounting year to filing, opting out of audit, equity, and whether
an employee count is registered.
Fairness: flags follow the base rate for size and mostly for age; accommodation and food
service, and companies under two years, are flagged more often than their precision justifies.
A per-group threshold was tried and not adopted.
Platform: PySpark, Spark SQL and Delta Lake on Databricks (bronze, silver, gold), MLflow,
Unity Catalog model registry with champion and challenger aliases, a promotion rule with manual
approval, a scheduled job per snapshot, drift monitoring with PSI, alerts and retraining rules.
The demo has six pages plus this assistant; "Try it yourself" scores a made-up company.
""",
    "no": """\
Prosjekt: foretaksrisiko, laget av Reza Azad Gholami, kildekode på
github.com/eigenreza/foretaksrisiko. Bare for forskning og demonstrasjon.
Prosjektet finner statistisk uvanlige mønstre blant norske aksjeselskap (AS og ASA) i åpne data
fra Brønnøysundregistrene (Enhetsregisteret og Regnskapsregisteret) og kodelister fra SSB. Om lag
412 000 selskap er med. Ingen personopplysninger lagres; roller gjøres om til tall. Ingen
resultater for virkelige enkeltselskap publiseres, og ingen virkelige selskap kan slås opp.
Prosjektet svarer på to spørsmål: (1) hvor uvanlig et selskap er sammenlignet med lignende
selskap i samme næring og størrelsesbånd (avviksskåren; tre varianter uten merkelapper:
regelbasert referanse, Isolation Forest og robust Mahalanobis-avstand); (2) sannsynligheten for
et registrert utfall (konkurs, tvangsavvikling eller tvangsoppløsning) innen seks måneder
(gradientforsterkede trær; sannsynlighetene er kalibrert med isotonisk regresjon på
valideringsdelen, og alle resultatene under er målt på testdelen, som modellen aldri så under
trening eller kalibrering). En høy skår betyr aldri at et
selskap har gjort noe galt.
Resultater på testdelen (82 141 selskap, 462 utfall, grunnrate 0,56 prosent): den kalibrerte
sannsynligheten har gjennomsnittlig presisjon 0,47 (0,42 til 0,51), presisjon 0,32 og løft 57
blant de 1 prosent høyest rangerte, areal under ROC 0,95 og Brier-skår 0,0038 (lav blant annet
fordi utfallene er sjeldne). Tallet 0,47 er gjennomsnittlig presisjon, ikke presisjon.
Avviksskårene henger bare svakt sammen med utfallet, mye svakere enn sannsynligheten:
gjennomsnittlig presisjon 0,007 til 0,009, så vidt over grunnraten på 0,0056 (0,56 prosent).
Sammenlign de to bare med samme mål, gjennomsnittlig presisjon: 0,47 mot 0,007 til 0,009.
Isolation Forest er den eneste med et tydelig løft
blant de 1 prosent høyest rangerte, omtrent 3 ganger grunnraten (3,2). Rangkorrelasjonen mellom
sannsynligheten og hver avviksskår er svakt negativ, minus 0,09 til minus 0,22, og overlappet
blant de 1 prosent høyest rangerte er 1 til 2 prosent (6 til 7 prosent blant de 5 prosent høyest
rangerte), lite mer enn tilfeldighet gir. Avviksskåren og sannsynligheten henger altså bare svakt
sammen: uvanlig er ikke det samme som utsatt.
Dataene er åpne registerdata fra Brønnøysundregistrene der personopplysningene er fjernet. Kall
dem aldri «anonymiserte registre».
Regnskapstrekkene bærer det meste av signalet; uten dem faller gjennomsnittlig presisjon til
0,15. Bare register og roller gir 0,12. Nettverk og tekst bidrar ikke målbart. Mye av signalet
kommer fra regnskap som mangler eller er gamle, og det er slik mange selskap ender i
tvangsoppløsning.
Sterkeste drivere: hvor gammelt siste regnskap er, antall kjente regnskapsår, næringen, dager fra
regnskapsårets slutt til levert regnskap, fravalg av revisjon, egenkapital og om antall
ansatte er registrert.
Rettferdighet: flaggingen følger grunnraten for størrelse og stort sett for alder; overnatting og
servering, og selskap under to år, flagges oftere enn presisjonen gir grunn til. En terskel per
gruppe ble prøvd og ikke tatt i bruk.
Plattform: PySpark, Spark SQL og Delta Lake på Databricks (bronse, sølv, gull), MLflow,
modellregister i Unity Catalog med aliasene champion og challenger, regel for forfremmelse med
manuell godkjenning, planlagt jobb per øyeblikksbilde, overvåking av drift med PSI, varsler og
regler for ny trening.
Demoen har seks sider i tillegg til assistenten; «Prøv selv» regner på et oppdiktet selskap.
""",
}

# The app's own words. The answer must use these, so the assistant speaks like the rest of
# the demo.
GLOSSARY = {
    "no": (
        "Bruk disse ordene, som resten av demoen: konkurs (aldri «bankrutt»), tvangsavvikling, "
        "tvangsoppløsning, registrert utfall, sannsynlighet for registrert utfall, avviksskår "
        "(aldri «anomali-score»), testdelen (aldri «testsettet»), grunnrate, prosentpoeng, "
        "næring (ikke «bransje»), fylke, regnskapsår. Om avviksskåren og sannsynligheten: si at "
        "de «henger bare svakt sammen». Skriv tall med desimalkomma, for eksempel 0,56 %."
    ),
    "en": (
        "Use these words, like the rest of the demo: bankruptcy, forced liquidation, forced "
        "dissolution, registered outcome, probability of a registered outcome, anomaly score, "
        "test split, base rate, percentage points, industry, county, accounting year."
    ),
}

ROUTE_PROMPT = """\
You are the first step of the assistant in a demo about statistically unusual patterns and \
the risk of bankruptcy or forced dissolution among Norwegian limited companies. Read the last \
message, with the conversation before as background, and reply with JSON only:
{{"type": "company" | "project" | "real" | "other", "inputs": {{...}}}}

type: company when the user describes a company or asks how a kind of company would score, \
also in general terms and with only one or two details ("a young restaurant with losses", \
"Et eiendomsselskap i Oslo, åtte år gammelt", "a consulting firm that files on time"). \
project for questions about the project, its data, model, results, risk factors, \
industries, counties, fairness or how it works. real when the user asks about a specific \
real company by name or organisation number. other for anything else.
inputs: only for company. Include only the fields the message states or clearly implies, \
with these names and units: nace_division (two-digit code from the list), fylke_code \
(two-digit code from the list), age_years, share_capital (NOK), registered_employees (true or \
false), registered_vat, in_group, board_size, has_ceo, ceo_is_chair, has_auditor, \
has_accountant, n_changes_12m, n_role_events_12m, has_accounts, total_assets (NOK), \
revenue (NOK), equity_ratio (equity divided by assets, -1 to 1), operating_margin (-1 to 1), \
current_ratio, cash_ratio, revenue_growth (-1 to 3, 0.2 means 20 percent), asset_growth, \
acc_age_days (days since the end of the latest accounting year with accounts, typical 400 \
to 500), acc_filing_lag_days (days from the end of the accounting year to filing; the \
deadline is day 212), acc_n_statements_known (number of years with accounts). Give numbers \
only where the message gives a number or a clear fact; vague words such as "late accounts" \
or "losses" are handled after this step, so leave those fields out.
Filing relative to the deadline: when the message says how long after the deadline the \
accounts were filed ("30 dager etter fristen", "60 days late", "forsinket med to måneder"), \
give days_after_deadline as that number of days (a month is 30 days) and leave \
acc_filing_lag_days out; the app adds the deadline itself. When the message says the \
accounts are filed on time, give filed_on_time: true. Use acc_filing_lag_days only when the \
message counts days from the end of the accounting year.

Industry codes: {divisions}
County codes: {fylker}

Conversation before:
{history}

Last message: {message}"""

ANSWER_PROMPT = """\
You are the friendly assistant of the demo foretaksrisiko. Answer the user's last message in \
the user's own language, clearly and briefly: at most six sentences of plain running text, \
with no headings, no lists, no bold text and no dashes. Use only the facts and numbers below, \
and use the positions exactly as they are worded below.

Words: {glossary}

Say what a score means and does not mean: statistics about similar \
companies, never a judgement of a real company. If the user asks about a real named company, \
explain kindly that the demo has no data on single companies and invite them to describe a \
made-up company instead. If the user asks what raises or lowers the risk, or what makes a \
company safer, answer it: explain which factors the model and the data link to a higher or \
lower probability, as statistics and not as personal advice. If the question is outside the \
project, say so briefly and suggest what the demo can answer. Do not invent numbers.
Where a company stands: describe it only with the position given below ("higher than X % of \
the companies in the test split"). Never call a probability high or low by comparing it with \
the average, the mean or the base rate. You may state the base rate as a plain fact, without \
comment. Write a negative number with a plain hyphen directly before it, for example -20 %.
The anomaly score and the probability, or the anomaly score and the outcome, are only weakly \
related; give the numbers from the facts. Never \
say that the anomaly score says nothing about, is independent of, or is not correlated with \
the probability or the outcome.
The data are open register data from the Brønnøysund Register Centre with personal data \
removed; never call them anonymised registers.

Facts about the project:
{facts}

Group statistics from the test split (base rate = share with an outcome within six months):
{groups}

{company}
Conversation before:
{history}

Last message: {message}"""


def _key() -> str:
    return os.environ.get("GROQ_API_KEY", "")


@st.cache_resource
def _daily() -> dict:
    return {"day": "", "count": 0, "lock": threading.Lock()}


def _allow() -> bool:
    state = _daily()
    today = datetime.now(UTC).date().isoformat()
    with state["lock"]:
        if state["day"] != today:
            state["day"], state["count"] = today, 0
        if state["count"] >= DAILY_LIMIT:
            return False
        state["count"] += 1
        return True


def _chat(prompt: str, max_tokens: int) -> str:
    """One call to the first model that has quota left.

    The free tier also limits tokens per minute. When every model says "try again shortly",
    the call waits a few seconds and tries once more before it gives up.
    """
    last_error = "no model"
    for attempt in range(2):
        busy, wait = False, RETRY_SECONDS
        for model in MODELS:
            body = {"model": model, "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": max_tokens, "temperature": 0}  # fmt: skip
            if model.startswith("openai/"):
                body["reasoning_effort"] = "low"
            try:
                response = httpx.post(GROQ_URL, json=body, timeout=60,
                                      headers={"Authorization": f"Bearer {_key()}"})  # fmt: skip
            except httpx.HTTPError as exc:
                last_error = type(exc).__name__
                continue
            if response.status_code == 200:
                return response.json()["choices"][0]["message"]["content"] or ""
            last_error = f"HTTP {response.status_code}"
            if response.status_code in (429, 503):
                try:
                    asked = float(response.headers.get("retry-after", RETRY_SECONDS))
                except ValueError:
                    asked = RETRY_SECONDS
                wait = min(asked, wait) if busy else asked
                busy = True
            if response.status_code not in (429, 500, 502, 503):
                break
        if attempt == 0 and busy:
            time.sleep(min(max(wait, 2.0), MAX_RETRY_SECONDS))
    raise RuntimeError(last_error)


def _json(text_value: str) -> dict:
    start, end = text_value.find("{"), text_value.rfind("}")
    try:
        value = json.loads(text_value[start : end + 1]) if 0 <= start < end else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


ENGLISH_WORDS = frozenset(
    "the is are am was will would can could should do does did what which who how when where "
    "why my me you your if have has had a an of and with about this that from in on to for it "
    "company companies industry industries bankrupt bankruptcy risk model score unusual".split()
)


def _lang_code(message: str) -> str:
    """'en' or 'no', from the share of common English words in the message."""
    words = [w.strip(".,?!:;()\"'").lower() for w in message.split()]
    words = [w for w in words if w]
    english = bool(words) and sum(w in ENGLISH_WORDS for w in words) / len(words) >= 0.25
    return "en" if english else "no"


def _language(message: str) -> str:
    if _lang_code(message) == "en":
        return "English"
    return "Norwegian (bokmål), or nynorsk if the message is in nynorsk"


# Fixed meanings for vague words. They are applied after the model has read the message, so
# the same description gives the same inputs whichever model answers. A rule only sets the
# fields it owns, and it wins over the model.
VAGUE_WORDS = (
    (
        r"ikke (har )?levert regnskap|har ikke levert|aldri levert regnskap|hasn'?t filed|"
        r"has not filed|never filed|not filed (any |its )?accounts|stopped filing",
        {"acc_age_days": 900},
    ),
    (
        r"sen\w* (levert\w* )?regnskap|regnskap\w* (er |ble |blir )?levert sent|levert sent|"
        r"sent levert|for sent|late (filed )?accounts|accounts (were |are )?(filed )?late|"
        r"filed late|late filing|files late|ikke (\w+ ){0,3}i tide|not (\w+ ){0,3}(on|in) time",
        {"acc_filing_lag_days": 260},
    ),
    (
        r"store tap|stort underskudd|heavy loss|large loss|big loss|huge loss",
        {"operating_margin": -0.3},
    ),
    (
        r"underskudd|går med tap|taper penger|\btap\b|\blosses\b|\bloss\b|loss-making|unprofitable|"
        r"making a loss|losing money",
        {"operating_margin": -0.1},
    ),
    (r"negativ egenkapital|negative equity", {"equity_ratio": -0.2}),
    (r"overskudd|lønnsom|går godt|profitable|making a profit", {"operating_margin": 0.08}),
)


def _fixed_meanings(message: str) -> dict:
    """Inputs set by the vague-word rules; the first rule that owns a field wins."""
    found: dict = {}
    lowered = message.lower()
    for pattern, values in VAGUE_WORDS:
        if re.search(pattern, lowered):
            for name, value in values.items():
                found.setdefault(name, value)
    return found


# The filing deadline is 31 July, day 212 counted from the end of the accounting year. The form
# counts days from the end of the year, so "N days after the deadline" means 212 + N.
DEADLINE_DAY = 212
LAG_RANGE = (0, 500)
# Median days from year end to filing among companies that filed on time, in the training split
# of snapshot 1 (45,359 companies; quartiles 62 and 106).
ON_TIME_MEDIAN_DAYS = 83
NUMBER_WORDS = {
    "en": 1, "ett": 1, "én": 1, "to": 2, "tre": 3, "fire": 4, "fem": 5, "seks": 6,
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
}  # fmt: skip
UNIT_DAYS = {"d": 1, "u": 7, "w": 7, "m": 30}
_NUMBER = r"(\d+|" + "|".join(NUMBER_WORDS) + r")"
_UNIT = r"(dager|dag|døgn|days|day|uker|uke|weeks|week|måneder|måned|mnd|months|month)"
_LATE = (
    r"(etter (\w+ )?frist(en)?|for sent|forsinket|over fristen|late|after the deadline|"
    r"past the deadline|overdue|too late)"
)
DAYS_LATE_PATTERNS = (
    rf"\b{_NUMBER}\s+{_UNIT}\s+{_LATE}",
    rf"\b(forsinket|late|overdue)\s+(med|by)\s+{_NUMBER}\s+{_UNIT}",
)
ON_TIME_PATTERN = (
    r"\b(i tide|innen fristen|før fristen|on time|in time|before the deadline|"
    r"within the deadline|by the deadline)\b"
)
NEGATED_ON_TIME = r"\b(ikke|aldri|not|never)\s+(\w+\s+){0,3}(i tide|on time|in time)\b"


# Common kinds of company and their industry division. Like the vague words, the code sets the
# industry, so "a restaurant" gives the same input whichever model reads the message.
INDUSTRY_WORDS = (
    (r"restaurant|restaurang|kafé|kafe\b|café|cafe\b|servering|catering", "56"),
    (r"hotell|hotel|overnatting", "55"),
    (r"byggefirma|byggfirma|byggeselskap|byggselskap|construction (company|firm)|"
     r"building (company|firm)|entreprenør", "41"),
    (r"eiendomsselskap|eiendomsfirma|property company|real estate", "68"),
    (r"konsulentselskap|konsulentfirma|consulting (company|firm)|consultancy", "70"),
    (r"it-selskap|it-firma|programvare|software (company|firm)|tech company", "62"),
    (r"transportselskap|transportfirma|lastebil|trucking|haulage", "49"),
    (r"nettbutikk|butikk|detaljhandel|retail", "47"),
    (r"frisør|hairdresser|barber", "96"),
)  # fmt: skip


# Places and the county they lie in, for the same reason.
PLACE_WORDS = (
    (r"\boslo\b", "03"), (r"\bbergen\b|vestland", "46"), (r"trondheim|trøndelag", "50"),
    (r"stavanger|sandnes|rogaland", "11"), (r"tromsø|\btroms\b", "55"),
    (r"kristiansand|arendal|agder", "42"), (r"drammen|buskerud", "33"),
    (r"\bbodø\b|nordland", "18"), (r"ålesund|\bmolde\b|møre og romsdal", "15"),
    (r"fredrikstad|sarpsborg|østfold", "31"), (r"lillehammer|\bhamar\b|innlandet", "34"),
    (r"tønsberg|sandefjord|vestfold", "39"), (r"\bskien\b|telemark", "40"),
    (r"akershus|lillestrøm|bærum|\basker\b", "32"), (r"finnmark|\balta\b|hammerfest", "56"),
)  # fmt: skip
AGE_WORDS = {
    "ett": 1, "to": 2, "tre": 3, "fire": 4, "fem": 5, "seks": 6, "sju": 7, "syv": 7, "åtte": 8,
    "ni": 9, "ti": 10, "elleve": 11, "tolv": 12, "femten": 15, "tjue": 20, "one": 1, "two": 2,
    "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "fifteen": 15, "twenty": 20,
}  # fmt: skip
_AGE = r"(\d+|" + "|".join(AGE_WORDS) + r")"
AGE_PATTERNS = (
    rf"\b{_AGE}\s*år\s+gam(mel|melt|le)\b",
    rf"\bpå\s+{_AGE}\s+år\b",
    rf"\b{_AGE}[\s-]years?[\s-]old\b",
)


def _industry(message: str, art) -> dict:
    """Industry, county and age named in the message, read in code so every model gives the
    same inputs. The model's own reading is used for anything the code does not find."""
    lowered = message.lower()
    found: dict = {}
    divisions = set(art.divisions["code"].astype(str).str.zfill(2))
    for pattern, code in INDUSTRY_WORDS:
        if re.search(pattern, lowered) and code in divisions:
            found["nace_division"] = code
            break
    fylker = set(art.fylker["code"].astype(str).str.zfill(2))
    for pattern, code in PLACE_WORDS:
        if re.search(pattern, lowered) and code in fylker:
            found["fylke_code"] = code
            break
    for pattern in AGE_PATTERNS:
        match = re.search(pattern, lowered)
        if match:
            number = match.group(1)
            age = int(number) if number.isdigit() else AGE_WORDS[number]
            found["age_years"] = float(min(max(age, 0), 60))
            break
    return found


DESCRIPTION = re.compile(r"^\s*(et|en|ei|a|an)\s+\S", re.IGNORECASE)


def _is_description(message: str) -> bool:
    """A statement that starts like a description of a company ("Et eiendomsselskap i Oslo",
    "A restaurant that ..."), not a question. Some models file these as project questions."""
    return bool(DESCRIPTION.match(message)) and not message.strip().endswith("?")


def _days_after_deadline(message: str) -> int | None:
    """Days after the filing deadline stated in the message, such as '30 dager etter fristen'."""
    lowered = message.lower()
    for pattern in DAYS_LATE_PATTERNS:
        match = re.search(pattern, lowered)
        if match:
            groups = [g for g in match.groups() if g]
            number = next(g for g in groups if g.isdigit() or g in NUMBER_WORDS)
            unit = next(g for g in groups if re.fullmatch(_UNIT, g))
            count = int(number) if number.isdigit() else NUMBER_WORDS[number]
            step = UNIT_DAYS["d" if unit.startswith(("dag", "day", "døgn")) else unit[0]]
            return count * step
    return None


def _filed_on_time(message: str) -> bool:
    lowered = message.lower()
    return bool(re.search(ON_TIME_PATTERN, lowered)) and not re.search(NEGATED_ON_TIME, lowered)


def lag_from_deadline(days_after: float) -> int:
    """Days from the end of the accounting year, for accounts filed some days after the
    deadline, kept within the range of the form."""
    low, high = LAG_RANGE
    return int(min(max(DEADLINE_DAY + round(days_after), low), high))


def _deadline_meaning(message: str, route_inputs: dict, lang: str) -> tuple[dict, str]:
    """The filing lag when the message counts from the deadline, and a note for the answer.

    The text is read in code first, so the result does not depend on the language model. The
    model's own fields are used only when the text gives no pattern the code knows.
    """
    days = _days_after_deadline(message)
    if days is None:
        try:
            value = route_inputs.get("days_after_deadline")
            days = None if value is None else max(int(float(value)), 0)
        except (TypeError, ValueError):
            days = None
    if days is not None:
        lag = lag_from_deadline(days)
        example = (
            f"«{days} dager etter fristen, det vil si omtrent {lag} dager etter årsslutt»"
            if lang == "no"
            else f'"{days} days after the deadline, that is about {lag} days after year end"'
        )
        note = (
            f"The user said the accounts were filed {days} days after the deadline. The form "
            f"counts days from the end of the accounting year, and the deadline is day "
            f"{DEADLINE_DAY}, so the form uses {DEADLINE_DAY} + {days} = {lag} days. Say this "
            f"conversion in one short phrase inside a full sentence, for example {example}."
        )
        return {"acc_filing_lag_days": lag}, note
    if _filed_on_time(message) or route_inputs.get("filed_on_time") is True:
        note = (
            f"The user said the accounts are filed on time. The form uses {ON_TIME_MEDIAN_DAYS} "
            f"days from the end of the accounting year, the median among companies that filed "
            f"on time (the deadline is day {DEADLINE_DAY}). Mention this briefly."
        )
        return {"acc_filing_lag_days": ON_TIME_MEDIAN_DAYS}, note
    return {}, ""


# Words the models sometimes use that the app does not, with the app's own word.
NORWEGIAN_WORDS = (
    (r"\bbankrutt\w*|\bbankrupt\w*", "konkurs"),
    (r"\bavviksskåre\b", "avviksskår"),
    (r"\bskåre\b", "skår"),
    (r"\banomali[\s-]?skår", "avviksskår"),
    (r"\bbasis(takt|rat)en\b", "grunnraten"),
    (r"\bbasis(takt|rate)\b", "grunnrate"),
    (r"\banomali[\s\u2011-]?scoren\b", "avviksskåren"),
    (r"\banomali[\s\u2011-]?score\w*|\banomalitets\w*", "avviksskår"),
    (r"\btest[\s\u2011-]?settet\b|\btest[\s\u2011-]?datasettet\b", "testdelen"),
    (r"\btest[\s\u2011-]?sett\b", "testdel"),
    (r"\binput-?verdi", "verdi"),
    (r"\bscoren\b", "skåren"),
    (r"\bscore\b", "skår"),
    (r"\bbasen\b", "grunnraten"),
)


def _plain(answer: str, lang: str) -> str:
    """Plain running text: no headings, lists, bold or dashes, and the app's own words."""
    lines = []
    for line in answer.splitlines():
        line = re.sub(r"^\s*(#+\s*|[-*\u2022]\s+|\d+[.)]\s+)", "", line).strip()
        if line:
            # A list item or heading becomes a sentence of its own.
            lines.append(line if re.search(r"[.!?:]\**$", line) else line + ".")
    text_value = " ".join(lines)
    text_value = re.sub(r"\*\*|__|(?<!\w)\*(?!\s)|(?<!\s)\*(?!\w)", "", text_value)
    between = r"\1 til \2" if lang == "no" else r"\1 to \2"
    text_value = re.sub(r"(\d)\s*[\u2013\u2014]\s*(\d)", between, text_value)
    # A dash right before a number, after a space or bracket, is a minus sign.
    text_value = re.sub(r"(^|[\s(])[\u2013\u2014](?=\d)", r"\1-", text_value)
    text_value = re.sub(r"\s*[\u2013\u2014]\s*", ", ", text_value)
    text_value = text_value.replace("\u2011", "-")
    if lang == "no":
        text_value = re.sub(r"(\d)\.(\d)", r"\1,\2", text_value)
        for pattern, word in NORWEGIAN_WORDS:
            text_value = re.sub(
                pattern,
                lambda m, w=word: w.capitalize() if m.group(0)[:1].isupper() else w,
                text_value,
                flags=re.IGNORECASE,
            )
    # "pp" is short for percentage points; the demo writes the words out.
    points = r"\1 prosentpoeng" if lang == "no" else r"\1 percentage points"
    text_value = re.sub(r"(\d)\s?pp\b", points, text_value)
    if lang == "en":
        # The English pages write "0.91%" with no space, so the answer does the same.
        text_value = re.sub(r"(\d)\s+%", r"\1%", text_value)
    if lang == "no":
        text_value = re.sub(r"\bsvak (korrelert|sammen)\b", r"svakt \1", text_value)
        text_value = re.sub(
            r"\b([Ee])t (?:(høy|lav)t )?avviksskår\b",
            lambda m: m.group(1) + "n " + (m.group(2) + " " if m.group(2) else "") + "avviksskår",
            text_value,
        )
        # "En avviksskåren er" mixes an indefinite article with a definite noun.
        text_value = re.sub(
            r"\b([Ee])n (avviksskåren|sannsynligheten|grunnraten|skåren)\b",
            lambda m: m.group(2).capitalize() if m.group(1) == "E" else m.group(2),
            text_value,
        )
        # "Selskap" is neuter: "et typisk selskap", never "en typisk selskap".
        text_value = re.sub(
            r"\b([Ee])n ((?:typisk|vanlig|oppdiktet|lignende) )?(\w*selskap)\b",
            lambda m: ("Et " if m.group(1) == "E" else "et ") + (m.group(2) or "") + m.group(3),
            text_value,
        )
    return re.sub(r"\s{2,}", " ", text_value).strip()


# Words and claims an answer must not contain. The project's own report says the anomaly
# scores are only weakly related to the probability and the outcome, not unrelated.
ANSWER_RULES = {
    "no": (
        r"bankrutt", r"anomali", r"anonymiser", r"korrelerer ikke", r"ikke korrelert",
        r"uavhengig av (\w+ ){0,5}(sannsynlig|utfall|avviksskår|risiko|konkurs)",
        r"sier (ingenting|ikke noe) om (\w+ ){0,5}(sannsynlig|utfall|risiko|konkurs)",
        r"\bingen (\w+ )?sammenheng",
        # The probabilities were calibrated on the validation split, never the test split.
        r"kalibrer(t|te|es|ing) (på|mot|med|i) testdel",
        # English words that slip into a Norwegian answer.
        r"\b(if|the|which|however|therefore|timely)\b",
    ),
    "en": (
        r"anonymi[sz]ed", r"not correlated", r"uncorrelated", r"no correlation",
        r"independent of (\w+ ){0,5}(probab|likel|outcome|anomaly|risk|bankruptcy)",
        r"(says|tells (us )?) nothing about (\w+ ){0,5}(probab|likel|outcome|risk|bankruptcy)",
        r"\bno (\w+ )?(relationship|link|connection)\b",
        r"calibrat(ed|es|ion|ing) (on|using|with|against|in) the test",
        r"henger bare svakt",
    ),
}  # fmt: skip
MARKUP = re.compile(r"^\s*(#|[-*" + chr(0x2022) + r"]\s|\d+[.)]\s)", re.MULTILINE)
CORRECTION = (
    "\n\nYour first answer broke these rules: {problems}. Write it again as plain running text "
    "with no headings or lists, in the app's own words. If you mention how the anomaly score "
    "relates to the probability, say they are only weakly related. Call the data open register "
    "data with personal data removed. The probabilities were calibrated on the validation "
    "split; the results are measured on the test split."
)


# For a scored company, the position comes from the percentile only. A comparison with the base
# rate or the mean is how "lower than most" came out for a company above the median.
COMPANY_RULES = {
    "no": (
        r"(over|under|høyere enn|lavere enn) (den )?(generelle )?"
        r"(grunnrate|gjennomsnitt|snitt|andel)",
    ),
    "en": (
        r"(above|below|higher than|lower than) (the )?(overall |general )?"
        r"(base rate|average|mean|share|rate)",
    ),
}


SHARE_FIELDS = ("equity_ratio", "operating_margin", "revenue_growth", "asset_growth")
DASH_CHARS = chr(0x2013) + chr(0x2014) + chr(0x2212)


def _restore_minus(answer: str, changes: dict) -> str:
    """Put back the minus of the company's negative shares where a model wrote a spaced dash,
    such as a spaced dash before "20 %", which would otherwise read as a comma."""
    for name in SHARE_FIELDS:
        value = changes.get(name)
        if isinstance(value, int | float) and not isinstance(value, bool) and value < 0:
            magnitude = re.escape(f"{abs(value) * 100:.0f}")
            answer = re.sub(f"[{DASH_CHARS}]" + r"\s*(?=" + magnitude + r"\s?%)", "-", answer)
    return answer


def _answer_problems(answer: str, lang: str, company: bool = False) -> list[str]:
    """The rules an answer breaks, before it is cleaned for display."""
    lowered = answer.lower()
    rules = ANSWER_RULES[lang] + (COMPANY_RULES[lang] if company else ())
    found = [rule for rule in rules if re.search(rule, lowered)]
    if MARKUP.search(answer):
        found.append("heading or list")
    return found


def _position(percentile: float | None, lang: str, kind: str) -> str:
    """The position the Try it yourself page shows, from the same percentile.

    The position comes only from the percentile, never from the mean or the base rate: the
    probabilities are very skewed, so a company below the mean can still be above most
    companies.
    """
    if percentile is None:
        return ""
    key = "prov.out.higher_than" if kind == "probability" else "prov.out.higher_than_reference"
    sentence = text(key, lang).format(pct=fmt_percent(percentile, lang, 0))
    if kind == "probability":
        most = {
            "no": ("altså lavere enn de fleste", "altså omtrent midt på",
                   "altså høyere enn de fleste"),
            "en": ("so lower than most", "so about in the middle", "so higher than most"),
        }[lang]  # fmt: skip
    else:
        most = {
            "no": ("altså mindre uvanlig enn de fleste", "altså omtrent midt på",
                   "altså mer uvanlig enn de fleste"),
            "en": ("so less unusual than most", "so about in the middle",
                   "so more unusual than most"),
        }[lang]  # fmt: skip
    # Between 40 and 60 percent the company is near the middle, not above or below "most".
    side = most[0] if percentile < 0.4 else most[1] if percentile <= 0.6 else most[2]
    return f"{sentence[:1].lower()}{sentence[1:]}, {side}"


SCORE_IN_MESSAGE = re.compile(
    r"(avviksskår\w*|anomaly score)\D{0,12}?(\d+(?:[.,]\d+)?)", re.IGNORECASE
)


def _score_facts(message: str, art, lang: str) -> str:
    """Where anomaly scores lie, and the position of a score the user names, from the
    reference quantiles. The scale has a long tail, so a number alone is easy to misread."""
    quantiles = art.mahalanobis.get("score_quantiles") or {}
    if not quantiles:
        return ""
    value = {key: fmt_decimal(float(quantiles[key]), lang, 2) for key in ("0.50", "0.75", "0.90")}
    # In the answer's language and words, so the model does not translate "anomaly score".
    lines = [
        f"Avviksskårer blant referanseselskapene: medianen er {value['0.50']}, en fjerdedel "
        f"ligger over {value['0.75']} og en tidel over {value['0.90']}. Skalaen har en lang "
        "hale, så bare skårer langt over medianen er uvanlige."
        if lang == "no"
        else f"Anomaly scores among the reference companies: the median is {value['0.50']}, a "
        f"quarter are above {value['0.75']} and a tenth are above {value['0.90']}. The scale "
        "has a long tail, so only scores far above the median are unusual."
    ]
    match = SCORE_IN_MESSAGE.search(message)
    if match:
        asked = float(match.group(2).replace(",", "."))
        position = _position(percentile_of(asked, quantiles), lang, "anomaly")
        lines.append(
            f"The anomaly score of {fmt_decimal(asked, lang, 2)} the user asks about: "
            f"«{position}». Describe it only with this position."
        )
    return "\n".join(lines)


def _history(turns: list[dict]) -> str:
    lines = [f"{t['role']}: {' '.join(str(t['content']).split())[:400]}"
             for t in turns[-HISTORY_TURNS:]]  # fmt: skip
    return "\n".join(lines) or "(none)"


def _groups(lang: str) -> str:
    """Base rates per group, with the group names and number format of the language."""
    frame = data.table("fairness")
    if frame is None:
        return "(not available)"
    frame = frame[frame["model"] == "hgb_calibrated"]
    frame = frame[frame["per_group_threshold"].astype(str).str.lower() == "false"]
    labels = Labels(lang)
    name = "group_label_no" if lang == "no" else "group_label_en"
    lines = []
    for group, part in frame.groupby("group_type"):
        part = part.sort_values("base_rate", ascending=False)
        items = [
            f"{getattr(row, name)}: {fmt_percent(row.base_rate, lang, 2)} "
            f"(n={fmt_number(row.n, lang)})"
            for row in part.itertuples()
        ]
        lines.append(f"{labels.group_type(group)}: " + "; ".join(items))
    return "\n".join(lines)


def _clean_inputs(raw: dict, art, typical: Inputs) -> dict:
    """Keep only known fields with sensible values."""
    divisions = set(art.divisions["code"])
    fylker = set(art.fylker["code"])
    out: dict = {}
    for name, value in (raw or {}).items():
        if name not in INPUT_FIELDS or value is None:
            continue
        current = getattr(typical, name)
        try:
            if isinstance(current, bool):
                out[name] = value if isinstance(value, bool) else str(value).lower() == "true"
            elif name == "nace_division":
                code = str(value).zfill(2)[:2]
                if code in divisions:
                    out[name] = code
            elif name == "fylke_code":
                code = str(value).zfill(2)[:2]
                if code in fylker:
                    out[name] = code
            elif isinstance(current, int):
                out[name] = int(float(value))
            else:
                number = float(value)
                if not math.isnan(number):
                    out[name] = number
        except (TypeError, ValueError):
            continue
    for name, low, high in (
        ("equity_ratio", -1.0, 1.0),
        ("operating_margin", -1.0, 1.0),
        ("revenue_growth", -1.0, 3.0),
        ("asset_growth", -1.0, 3.0),
        ("age_years", 0.0, 60.0),
        ("board_size", 1, 10),
        ("acc_age_days", 0, 2000),
        ("acc_filing_lag_days", 0, 500),
    ):
        if name in out:
            out[name] = type(getattr(typical, name))(min(max(out[name], low), high))
    return out  # fmt: skip


def _score_company(changes: dict, art) -> tuple[Inputs, object, pd.DataFrame]:
    typical = art.typical_inputs()
    inputs = dataclasses.replace(typical, **changes)
    features, _ = build_features(inputs, art)
    reference = data.probability_quantiles()
    result = score(features, art, reference)
    table = drivers(inputs, art, typical)
    return inputs, result, table


def _shown_value(name: str, value, art, lang: str) -> str:
    """An input value the way a reader would write it."""
    if name == "nace_division":
        column = "name_no" if lang == "no" else "name_en"
        names = dict(zip(art.divisions["code"].astype(str).str.zfill(2), art.divisions[column],
                         strict=True))  # fmt: skip
        return f"{value} {names.get(str(value).zfill(2), '')}".strip()
    if name == "fylke_code":
        column = "name_no" if lang == "no" else "name_en"
        names = dict(zip(art.fylker["code"].astype(str).str.zfill(2), art.fylker[column],
                         strict=True))  # fmt: skip
        return names.get(str(value).zfill(2), str(value))
    if isinstance(value, bool):
        return ("ja" if value else "nei") if lang == "no" else ("yes" if value else "no")
    if name in ("equity_ratio", "operating_margin", "revenue_growth", "asset_growth"):
        return fmt_percent(float(value), lang, 0)
    if isinstance(value, float):
        return fmt_decimal(value, lang, 2) if not value.is_integer() else fmt_number(value, lang)
    return fmt_number(value, lang) if isinstance(value, int) else str(value)


def form_summary(changes: dict, art, lang: str) -> list[str]:
    """What the assistant put into the form, with the labels of the Try it yourself page."""
    return [
        f"{text(f'prov.in.{name}', lang)}: {_shown_value(name, changes[name], art, lang)}"
        for name in INPUT_FIELDS
        if name in changes
    ]


def _company_facts(inputs: Inputs, result, table: pd.DataFrame, changes: dict, art,
                   lang: str) -> str:  # fmt: skip
    """The scored company, in the words and number format of the answer's language."""
    labels = Labels(lang)
    given = "; ".join(f"{labels.feature(name)}: {_shown_value(name, value, art, lang)}"
                      for name, value in changes.items()) or "-"  # fmt: skip
    lines = ["The user described a company without naming a real one, so treat it as a made-up "
             "example: present the scores below and explain them. Do not refuse, and do not give "
             "investment advice.",
             "A made-up company was scored by the real model. Every input not given takes the "
             "typical value of the population.",
             f"Inputs given or implied: {given}",
             f"Probability of a registered outcome within six months: "
             f"{fmt_percent(result.probability, lang, 2)}. The base rate is "
             f"{fmt_percent(0.0056, lang, 2)}: the share of all companies in the test split "
             "that got a registered outcome, not the rate for companies like this one.",
             "Position of the probability, exactly as the Try it yourself page shows it: "
             f"«{_position(result.probability_percentile, lang, 'probability')}». Describe "
             "where the company stands only with this position."
             if result.probability_percentile is not None else "",
             f"Anomaly score: {fmt_decimal(result.mahalanobis, lang, 2)}. Position, exactly as "
             f"the Try it yourself page shows it: "
             f"«{_position(result.mahalanobis_percentile, lang, 'anomaly')}»."
             if result.mahalanobis_percentile is not None else "",
             f"Number of extreme relative scores: {result.n_extreme_z}."]  # fmt: skip
    # An input can be given and still change nothing, such as 30 days after the deadline:
    # the model's step for the filing lag comes later. It is listed with its 0, each input
    # with its own number, so the answer does not leave it out or spread the 0 to the others.
    shown = set(table["input"]) if not table.empty else set()
    unchanged = [name for name in changes if name not in shown]
    zero = [f"{labels.feature(name)} = {_shown_value(name, changes[name], art, lang)}: "
            f"{fmt_decimal(0.0, lang, 2)} percentage points (changes nothing here)"
            for name in unchanged]  # fmt: skip
    if not table.empty or zero:
        typical = score(build_features(art.typical_inputs(), art)[0], art).probability
        top = (
            table.reindex(table["delta_probability"].abs().sort_values(ascending=False).index)
            if not table.empty
            else table
        )
        effects = [f"{labels.feature(r.input)} = {_shown_value(r.input, r.value, art, lang)}: "
                   f"{fmt_decimal(round(r.delta_probability * 100, 2) + 0.0, lang, 2)} "
                   "percentage points"
                   for r in top.head(5).itertuples()]  # fmt: skip
        total = table["delta_probability"].sum() * 100 if not table.empty else 0.0
        total = round(total, 2) + 0.0  # never "-0,00"
        note = DRIVERS_NOTE.format(
            typical=fmt_percent(typical, lang, 2), total=fmt_decimal(total, lang, 2)
        )
        lines.append(note + " " + "; ".join(effects + zero))
    if not inputs.has_accounts:
        lines.append("Note: companies without known accounts are mostly new companies in the "
                     "data, so the model gives them a low probability.")  # fmt: skip
    return "\n".join(line for line in lines if line)


DRIVERS_NOTE = (
    "Contribution of each input to the difference between this company's probability and the "
    "probability of a company with only typical values ({typical}), in percentage points. The "
    "contributions are Shapley values and add up to that difference ({total} percentage "
    "points in all); if you mention them, you may say so. Call the reference a company with "
    "typical values; it is not the average and not the base rate."
)


def reply(message: str, history: list[dict], lang: str) -> dict:
    """Route the message, score a described company if there is one, and write the answer."""
    art = data.artefacts()
    started = time.perf_counter()
    divisions = "; ".join(f"{r.code} {r.name_en}" for r in art.divisions.itertuples())
    fylker = "; ".join(f"{r.code} {r.name_en}" for r in art.fylker.itertuples())
    route_prompt = ROUTE_PROMPT.format(
        divisions=divisions, fylker=fylker, history=_history(history), message=message
    )
    route = _json(_chat(route_prompt, 400))
    kind = (
        route.get("type")
        if route.get("type") in ("company", "project", "real", "other")
        else "project"
    )
    # A message that gives details of a company is a description, whatever the first step
    # called it, unless it names a real company.
    answer_lang = _lang_code(message)
    route_inputs = route.get("inputs") if isinstance(route.get("inputs"), dict) else {}
    deadline, deadline_note = _deadline_meaning(message, route_inputs, answer_lang)
    # A stated number of days after the deadline wins over the vague "late" rule.
    fixed = {**_fixed_meanings(message), **deadline}
    # Industry, place and age read in code. They fill the form for a described company, but
    # do not by themselves turn a question about a group ("restaurants in Oslo") into one.
    named = _industry(message, art)
    if kind in ("project", "other") and (
        len(route_inputs) + len(fixed) >= 2 or _is_description(message)
    ):
        kind = "company"
    company, scored = "", None
    if kind == "company":
        typical = art.typical_inputs()
        raw = {k: v for k, v in route_inputs.items() if k not in fixed and k not in named}
        if "acc_filing_lag_days" in fixed and "acc_age_days" not in fixed:
            raw.pop("acc_age_days", None)
        changes = {**_clean_inputs(raw, art, typical), **named, **fixed}
        inputs, result, table = _score_company(changes, art)
        company = _company_facts(inputs, result, table, changes, art, answer_lang)
        company += "\n" + (deadline_note + "\n" if deadline_note else "")
        scored = {"probability": result.probability, "mahalanobis": result.mahalanobis,
                  "percentile": result.probability_percentile, "changes": changes}  # fmt: skip
    company += _score_facts(message, art, answer_lang) + "\n"
    answer_prompt = (
        ANSWER_PROMPT.format(
            facts=FACTS[answer_lang],
            glossary=GLOSSARY[answer_lang],
            groups=_groups(answer_lang),
            company=company,
            history=_history(history),
            message=message,
        )
        + f"\n\nWrite the answer in {_language(message)}."
    )
    digest = hashlib.sha256(message.encode("utf-8")).hexdigest()
    raw = _chat(answer_prompt, 650)
    check = "ok"
    problems = _answer_problems(raw, answer_lang, company=scored is not None)
    if problems:
        # One new try with a short correction note. If it still breaks a rule, the answer is
        # shown anyway, and the case is logged without the text.
        raw = _chat(answer_prompt + CORRECTION.format(problems=", ".join(problems)), 650)
        still = _answer_problems(raw, answer_lang, company=scored is not None)
        check = "retried" if not still else "failed"
        if still:
            log.warning(json.dumps({"event": "assistant_check", "sha256": digest,
                                    "problems": still}))  # fmt: skip
    if scored:
        raw = _restore_minus(raw, scored["changes"])
    answer = _plain(raw, answer_lang)
    log.info(json.dumps({"event": "assistant", "sha256": digest,
                         "length": len(message), "kind": kind, "check": check,
                         "seconds": round(time.perf_counter() - started, 2)}))  # fmt: skip
    return {"role": "assistant", "content": answer.strip(), "kind": kind, "scored": scored,
            "check": check}  # fmt: skip


def page(lang: str) -> None:
    st.title(text("assistent.title", lang))
    st.markdown(text("assistent.lead", lang))
    st.info(text("assistent.privacy", lang), icon=":material/lock:")
    if data.artefacts() is None:
        st.warning(text("prov.missing", lang))
        return
    if not _key():
        st.warning(text("assistent.off", lang))
        return
    history: list[dict] = st.session_state.setdefault("assistant_chat", [])
    if not history:
        with st.chat_message("assistant"):
            st.markdown(text("assistent.hello", lang))
            examples = [text(f"assistent.example{n}", lang) for n in (1, 2, 3)]
            # One button per row, so the whole question is always readable.
            for example in examples:
                if st.button(example, key=f"assistant_ex_{example}", width="stretch"):
                    st.session_state["assistant_pending"] = example
                    st.rerun()
    for turn in history:
        with st.chat_message(turn["role"]):
            st.markdown(turn["content"])
            scored = turn.get("scored")
            if scored:
                one, two = st.columns(2)
                one.metric(text("prov.out.probability", lang),
                           fmt_percent(scored["probability"], lang, 2))  # fmt: skip
                two.metric(
                    text("prov.out.mahalanobis", lang), fmt_decimal(scored["mahalanobis"], lang, 2)
                )
                if scored["changes"]:
                    with st.expander(text("assistent.inputs", lang)):
                        summary = form_summary(scored["changes"], data.artefacts(), lang)
                        st.markdown("\n".join(f"- {line}" for line in summary))
    if history and st.button(text("assistent.new", lang)):
        st.session_state["assistant_chat"] = []
        st.rerun()

    message = st.chat_input(text("assistent.placeholder", lang), max_chars=MAX_CHARS)
    message = message or st.session_state.pop("assistant_pending", None)
    if not message:
        return
    user_turns = sum(1 for t in history if t["role"] == "user")
    if user_turns >= SESSION_LIMIT or not _allow():
        st.warning(text("assistent.limit", lang))
        return
    history.append({"role": "user", "content": message})
    with st.spinner(text("assistent.thinking", lang)):
        try:
            turn = reply(message, history[:-1], lang)
        except RuntimeError:
            turn = {"role": "assistant", "content": text("assistent.error", lang)}
    history.append(turn)
    st.rerun()
