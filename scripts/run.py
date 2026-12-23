import os
from datetime import datetime
from dotenv import load_dotenv
import json
#from openai import OpenAI
from litellm import completion, embedding
import numpy as np

import argparse

# Load environment variables from .env file
load_dotenv()

# ------------------------------
# Parse command line arguments
# ------------------------------
parser = argparse.ArgumentParser(description="Run RAG SQL benchmark")

parser.add_argument(
    "--model",
    type=str,
    default="hosted_vllm/generator",
    help="Name of the LLM model"
)

parser.add_argument(
    "--embed_model",
    type=str,
    default="hosted_vllm/embedder",
    help="Name of the LLM model"
)

parser.add_argument(
    "--output_jsonl",
    type=str,
    default="results/DeepSeek-R1-1.5B.jsonl",
    help="Path to output JSONL file"
)

parser.add_argument(
    "--api_base",
    type=str,
    default="http://localhost:8000/v1",
    help="Base URL for the OpenAI API"
)

parser.add_argument(
    "--api_embed",
    type=str,
    default="http://localhost:8001/v1",
    help="Base URL for the OpenAI API embedding endpoint"
)

parser.add_argument(
    "--api_key",
    type=str,
    default=os.getenv("OPENAI_API_KEY", None),
    help="API key for the OpenAI API"
)

parser.add_argument(
    "--temperature",
    type=float,
    default=0.6,
    help="Temperature for the LLM"
)

parser.add_argument(
    "--max_tokens",
    type=int,
    default=2048,
    help="Maximum tokens for the LLM response"
)

parser.add_argument(
    "--reasoning_effort",
    type=str,
    default="none",
    help="Reasoning effort for the LLM. Set to enable reasoning."
)

parser.add_argument(
    "-v", "--verbose",
    action="store_true",
    help="Verbosity"
)

args = parser.parse_args()

# =========================================================
# CONFIG
# =========================================================
# (MODIFIED) merged benchmark file
VERBOSE = args.verbose

INPUT_JSON = "benchmark/benchmark.jsonl"

OUTPUT_JSONL = args.output_jsonl

DATA_DIR = "data/data"
METADATA_PATH = os.path.join(DATA_DIR, "metadata_parquet.json")

# Models and API configurations
MODEL_NAME = args.model
EMBED_MODEL = args.embed_model
API_BASE = args.api_base
API_EMBED = args.api_embed
API_KEY = args.api_key

# Sampling parameters
TEMPERATURE = args.temperature
MAX_TOKENS = args.max_tokens
REASONING_EFFORT = args.reasoning_effort
REASONING = REASONING_EFFORT != "none"

# RAG parameters
TOP_K = 3 # top-k used for table retrieval RAG
TOP_COLS = 5 # top-k used for column RAG

SYSTEM_PROMPT = """
You are an expert DuckDB SQL generator for the FloodSQL_Bench dataset.
You are aiding a disaster responder who is trying to prioritize the distribution of limited resources to areas that need them most.
Your task is to generate a query that will produce a priority ranking of census tracts by GEOID based on the specific disaster decision being made.
The result of the SQL query should contain three columns:
1. `GEOID` contains the id of each census tract, exactly as it is written in the data.
2. `score` contains the single metric calculated from the data that is used for ranking.
3. `score_rank` contains the rank of each tract as an integer. Low ranks mean higher priority for resource distribution.

Additionally, follow these rules in your response:
- Only rank census tracts within the requested metropolitan area(s).
- If `score` is null, `score_rank` should also be null.
- Score ties should be broken by increasing GEOID.
- Use only the tables and columns given in the metadata context.
- Do NOT output any reasoning, explanation, or analysis.
- Output only the final SQL query, with no comments and no semicolon.
- Your output must contain SQL code only.
- Any natural language or reasoning is strictly forbidden.
"""

# =========================================================
# HELPERS
# =========================================================
def check_verbose(*args):
    if VERBOSE:
        print(*args)

def embed(text: str):
    r = embedding(
        model=EMBED_MODEL,
        api_base=API_EMBED,
        input=text,
        api_key=API_KEY
    )
    return np.array(r["data"][0]["embedding"])


def cosine(a, b):
    """Cosine similarity"""
    denom = (np.linalg.norm(a) * np.linalg.norm(b) + 1e-10)
    return float(np.dot(a, b) / denom)


def clean_sql(sql: str):
    """Remove Markdown SQL fences"""
    return sql.strip().replace("```sql", "").replace("```", "").strip()


def flatten_sql(sql: str) -> str:
    """Flatten SQL to one line for consistency"""
    return " ".join(sql.split())


# =========================================================
# LOAD METADATA
# =========================================================
def load_metadata(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


# =========================================================
# BUILD TABLE + COLUMN DESCRIPTION CORPUS
# =========================================================
def build_table_index(meta):
    """
    Build a text description for each table for embedding retrieval.
    """
    table_texts = {}

    for table, info in meta.items():
        if table == "_global":
            continue

        desc_parts = [table]

        # Combine column names + descriptions
        for col in info.get("schema", []):
            cname = col.get("column_name", "")
            cdesc = col.get("description", "")
            desc_parts.append(f"{cname}: {cdesc}")

        table_texts[table] = "\n".join(desc_parts)

    return table_texts


def build_column_index(meta):
    """
    Build column-level description index for fine-grained RAG.
    Returns: col_index[table] = [(column_name, description_text)]
    """
    col_index = {}

    for table, info in meta.items():
        if table == "_global":
            continue

        items = []
        for col in info.get("schema", []):
            cname = col.get("column_name", "")
            cdesc = col.get("description", "")
            text = f"{cname}: {cdesc}"
            items.append((cname, text))

        col_index[table] = items

    return col_index


# =========================================================
# RAG: TABLE RETRIEVAL (TOP_K)
# =========================================================
def retrieve_tables(question, table_index, top_k):
    q_emb = embed(question)
    scores = []

    for table, text in table_index.items():
        t_emb = embed(text)
        scores.append((table, cosine(q_emb, t_emb)))

    # Sort by relevance and take TOP_K
    scores = sorted(scores, key=lambda x: x[1], reverse=True)
    top_tables = [t for t, s in scores[:top_k]]

    return top_tables, scores[:top_k]


# =========================================================
# RAG: COLUMN RETRIEVAL (TOP 5 PER TABLE)
# =========================================================
def retrieve_columns(question, col_index, chosen_tables):
    q_emb = embed(question)
    result = {}

    for table in chosen_tables:
        cols = col_index[table]
        col_scores = []

        for cname, ctext in cols:
            cemb = embed(ctext)
            score = cosine(q_emb, cemb)
            col_scores.append((cname, score, ctext))

        col_scores = sorted(col_scores, key=lambda x: x[1], reverse=True)

        # Keep top 5 (or fewer if not enough)
        top_cols = col_scores[:TOP_COLS]
        result[table] = top_cols

    return result


# =========================================================
# BUILD METADATA PROMPT
# =========================================================
def build_metadata_prompt(meta, chosen_tables, chosen_columns):
    """
    Build the RAG prompt containing:
    - Selected tables
    - Selected columns
    - Global rules
    - Notes
    - Join rules (key-based & spatial)
    """
    lines = []

    # ================================
    # SELECTED TABLES
    # ================================
    lines.append("[TABLES SELECTED]")
    for t in chosen_tables:
        lines.append(f"- {t}")

    # ================================
    # SELECTED COLUMNS
    # ================================
    lines.append("\n[COLUMNS SELECTED]")
    for t, cols in chosen_columns.items():
        for cname, score, cdesc in cols:
            lines.append(f"- {t}.{cname}: {cdesc}")

    # ================================
    # JOIN RULES
    # ================================
    jr = meta["_global"].get("join_rules", {})

    # key-based direct
    direct_pairs = jr.get("key_based", {}).get("direct", [])
    lines.append("\n[JOIN RULES: KEY-BASED DIRECT]")
    for it in direct_pairs:
        p = it.get("pair", [])
        if len(p) == 2:
            lines.append(f"- {p[0]}  <->  {p[1]}")

    # key-based concat
    concat_pairs = jr.get("key_based", {}).get("concat", [])
    lines.append("\n[JOIN RULES: KEY-BASED CONCAT]")
    for it in concat_pairs:
        p = it.get("pair", [])
        if len(p) == 2:
            lines.append(f"- {p[0]}  <->  {p[1]}")

    # spatial point-polygon
    ppairs = jr.get("spatial", {}).get("point_polygon", [])
    lines.append("\n[JOIN RULES: SPATIAL POINT-POLYGON]")
    for it in ppairs:
        p = it.get("pair", [])
        if len(p) == 2:
            lines.append(f"- {p[0]}  <->  {p[1]}")

    # spatial polygon-polygon
    poly_pairs = jr.get("spatial", {}).get("polygon_polygon", [])
    lines.append("\n[JOIN RULES: SPATIAL POLYGON-POLYGON]")
    for it in poly_pairs:
        p = it.get("pair", [])
        if len(p) == 2:
            lines.append(f"- {p[0]}  <->  {p[1]}")

    # global rules
    rules = meta["_global"].get("rules", {})
    lines.append("\n[RULES]")
    for k, v in rules.items():
        lines.append(f"- {k}: {v}")

    # notes
    notes = meta["_global"].get("notes", [])
    lines.append("\n[NOTES]")
    for n in notes:
        lines.append(f"- {n}")

    # spatial notes
    sp = meta["_global"].get("spatial_function_notes", [])
    lines.append("\n[SPATIAL-NOTES]")
    for s in sp:
        lines.append(f"- {s}")

    result = "\n".join(lines)

    if len(result) > 80000:
        result = result[:80000] + "\n...[TRUNCATED]..."
        print("⚠ Metadata prompt truncated to 80000 characters.")
        
    return result


# =========================================================
# MAIN SQL GENERATION PIPELINE
# =========================================================

def generate_sql_rag_embed():
    print("="*40)
    print("Running DecisionGeoSQL-Bench SQL generation script")
    start_time = datetime.now()
    print("Start time: %s" % start_time)
    check_verbose("Full arguments list:")
    check_verbose(f"""\
Filepaths
INPUT_JSON = {INPUT_JSON}
OUTPUT_JSONL = {OUTPUT_JSONL}
DATA_DIR = {DATA_DIR}
METADATA_PATH = {METADATA_PATH}

Models and API configurations
MODEL_NAME = {MODEL_NAME}
EMBED_MODEL = {EMBED_MODEL}
API_BASE = {API_BASE}
API_EMBED = {API_EMBED}
API_KEY = {API_KEY}

Sampling parameters
TEMPERATURE = {TEMPERATURE}
MAX_TOKENS = {MAX_TOKENS}
REASONING = {REASONING}
REASONING_EFFORT = {REASONING_EFFORT}

RAG parameters
TOP_K = {TOP_K}
TOP_COLS = {TOP_COLS}
        """
    )
    print("="*40)
    print()

    print("Loading metadata...")
    meta = load_metadata(METADATA_PATH)
    table_index = build_table_index(meta)
    col_index = build_column_index(meta)

    os.makedirs(os.path.dirname(OUTPUT_JSONL), exist_ok=True)
    fout = open(OUTPUT_JSONL, "w", encoding="utf-8")

    # 2) load merged benchmark
    print("Loading benchmark...")
    benchmark_episodes = []
    with open(INPUT_JSON, "r", encoding="utf-8") as f:
        for line in f:
            benchmark_episodes.append(json.loads(line))
            
    # 3) iterate over all prompts
    print("Iterating over benchmark prompts...")
    for i, item in enumerate(benchmark_episodes):
        n_prompts = len(benchmark_episodes)
        record = {
            "item_id": item["item_id"],
            "level": item["level"],
        }
        
        pid = item["item_id"]
        print("\n[%s] Processing episode %d of %d:" 
            % (pid, i+1, n_prompts))
        
        for para in ["canonical_prompt", "paraphrase_prompt"]:
            prompt = item[para]
            
            level = item["level"]
            print(prompt)

            # STEP 1: retrieve tables
            chosen_tables, table_scores = retrieve_tables(prompt, table_index, TOP_K)

            # STEP 2: retrieve columns
            chosen_columns = retrieve_columns(prompt, col_index, chosen_tables)

            # STEP 3: build metadata prompt
            metadata_prompt = build_metadata_prompt(meta, chosen_tables, chosen_columns)

            user_prompt = f"""
                Question:
                {prompt}

                Return only a single valid DuckDB SQL query.
                """

            # STEP 4: LLM
            try:
                resp = completion(
                    model=MODEL_NAME,
                    messages=[
                        {"role": "user", "content": SYSTEM_PROMPT},
                        {"role": "user", "content": metadata_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    temperature=TEMPERATURE,
                    api_key=API_KEY,
                    api_base=API_BASE,
                    max_tokens=MAX_TOKENS,
                    reasoning_effort=REASONING_EFFORT,
                    extra_body={
                        "chat_template_kwargs": {
                            "enable_thinking": REASONING,
                            "thinking": REASONING
                            }
                        }
                )
                print(resp)
                sql = clean_sql(resp["choices"][0]["message"]["content"])
                sql = flatten_sql(sql)
                reasoning = resp.choices[0].message.get("reasoning_content", None)

            except Exception as e:
                print(f"[ERROR] LLM failed on {pid}: {e}")
                sql = None
                reasoning = None

            record[para] = {
                "id": pid,
                "question": prompt,
                "generated_sql": sql,
                "reasoning": reasoning,
                "chosen_tables": chosen_tables,
                "chosen_columns": {
                    t: [c for c, _, d in cols] for t, cols in chosen_columns.items()
                },
                "table_scores": table_scores,
            }
        fout.write(json.dumps(record, ensure_ascii=False) + "\n")
        fout.flush()
        print()
    fout.close()
    print(f"\n[DONE] Saved SQL to {OUTPUT_JSONL}")
    print("End time: %s" % datetime.now())
    print("Total time: %s" % (datetime.now() - start_time))

if __name__ == "__main__":
    generate_sql_rag_embed()
