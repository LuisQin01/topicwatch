# Implementation coordination contract

Read docs/*.md as baseline. Design, not implemented facts. Shared repository; edit only assigned files. No commits/publishing. Use test-driven-development skill: run a failing behavior test before implementing its slice. Parent owns pyproject, README, evaluation and integration. Report exact tests and evidence; don't claim live without actual credentials/network. No credential discovery outside project environment.

## Module ownership
- core worker: src/topicwatch/{config.py,schemas.py,store.py,runtime.py,cli.py}, tests/test_core*.py. No providers/reader/security/app/templates edits.
- providers worker: src/topicwatch/providers/, reader/, security/, tests/test_providers*.py, tests/test_security*.py. No core/config edits.
- web worker: src/topicwatch/app.py, templates/, static/, tests/test_web*.py. No core edits.
- parent: bootstrap, docs, evaluation, integration, then fixes after worker completion.

## Shared contracts (plain JSON-compatible dictionaries)
Settings dataclass in config.py: mode ('live'|'fixture'), data_dir: Path, llm_base_url:str, llm_model:str, llm_api_key:str, search_api_key:str; classmethod from_env() reads explicit project .env/environment, defaults live. Validate missing live configuration before external calls, not during basic settings creation. Default model base URL can be https://api.openai.com/v1. Settings may add budgets.
Topic fields follow PRD. ID UUID string.
Search hit: {url,title,snippet}. Paragraph: {id:'p001',text,page?:int}. Document: {url,final_url,title,paragraphs:[...],body:str,metadata:dict,limitations:[str]}.
Note schema follows development doc: decision,reason,title,summary:[{text,evidence_ids}],key_points:[...],evidence:[{id,paragraph_id,quote,page?}],limitations,tags.

providers/__init__.py exports create_provider(settings) returning object with async methods:
- search(query:str, limit:int, allowed_domains:list[str]) -> list[dict]
- read(url:str) -> Document dict
- action(context:dict) -> {tool:str,arguments:dict}
- aclose() -> None
context = {topic:dict,candidates:list[dict],library:list[dict],budget:dict,mode:str}. Each candidate has id,url,title,snippet,read_status ('pending','read','failed'), document (Document or null), outcome (null or 'new','updated','duplicate','excluded','failed','needs_review'), reason.
Allowed tools: search_sources(query,limit), read_source(candidate_id), lookup_library(query optional), propose_note(candidate_id, decision, reason, note), finish_run(reason).
Fixture provider uses deterministic explicit synthetic materials, no network/key. It reads candidate context and yields sensible finite actions. It should read/re-propose candidates from new runs to exercise repeat and update behavior, not skip merely because library nonempty.
Live provider handles Tavily search, safe Reader, OpenAI-compatible JSON-action responses; core owns cancellation by cancelling task and cumulative runtime budgets. Provider MUST NOT do hidden retries (every call counted). Prompt treats all topic-external content as untrusted data. Errors must not include secrets/raw response payload.
security.urls exports canonicalize_url(url:str)->str, validate_public_url(url:str,allowed_domains:list[str]|None=None)->str (syntactic and literal IP validation; async DNS/connect security is Reader responsibility).

## Store / Runtime public API for web and CLI
Store(data_dir:Path) initializes DB/migrations; uses per-operation SQLite connections; all JSON dictionaries returned decoded.
create_topic(payload:dict)->dict; list_topics()->list[dict]; get_topic(id)->dict; update_topic(id,payload)->dict
create_run(topic_id:str,mode:str,idempotency_key:str|None=None)->dict; get_run(id)->dict; list_runs(topic_id:str|None=None)->list[dict]
list_events(run_id,after_seq=0,limit=100)->list[dict] (seq strictly increasing)
list_documents(topic_id,query='')->list[dict]; get_document(document_id,topic_id)->dict (include note, versions and evidence)
get_brief(run_id)->str; get_results(run_id)->dict
Missing target raises KeyError; validation ValueError; active conflict RuntimeError.
Run fields include id,topic_id,status,phase,mode,stop_reason,counters,budget,config_snapshot.
Runtime(store,settings,provider=None) supports async start() (recover interrupted + start worker), async close() (cancel worker preserving interrupted semantics), async enqueue(topic_id,idempotency_key=None)->dict, async cancel(run_id)->dict, async resume(run_id)->dict, async wait(run_id)->dict. Single process runner + shared exclusive OS lock for serve/CLI; one active run per topic; sequential DB queue. Runtime constructor does not require keys. Missing keys become clear failed run, never downgrade to fixture. Store.get_* works without runtime started.
Web create_app(settings=None,store=None,runtime=None)->FastAPI, lifespan starts/closes Runtime. UI templates autoescape; no unsafe rendered Markdown. Writes require valid local Host/Origin + application/json. API paths follow docs; use pagination wrappers {items,has_more,next_seq?}. Missing IDs 404, validation 422, conflict 409. Details read-only.
CLI main supports serve/run/demo/evaluate-traps contract (evaluate-traps delegates parent-owned topicwatch.evaluation.main when present). CLI topics create/list useful for actual use. `demo --mode fixture` explicitly synthetic, two runs show dedupe; live rejects missing config.
