# AgentBridge

**The data connectivity and knowledge layer for AI agents.**

> Status: pre-alpha. The foundations, the HubSpot, Salesforce and Zoho CRM
> connectors and the MCP server are built. The connectors have only been tested
> against stand-ins for the real systems, not live accounts. A database comes
> next; see the [roadmap](#roadmap).

**Contents**

1. [What is AgentBridge?](#what-is-agentbridge)
2. [How it works: the big picture](#how-it-works-the-big-picture)
3. [Step by step: what happens during a sync](#step-by-step-what-happens-during-a-sync)
4. [Step by step: what happens when an agent asks a question](#step-by-step-what-happens-when-an-agent-asks-a-question)
5. [What every file does](#what-every-file-does)
6. [Glossary](#glossary)
7. [For developers](#for-developers)
8. [Roadmap](#roadmap)

---

## What is AgentBridge?

Companies keep their customer information in business systems such as
HubSpot, Salesforce or Zoho CRM. AI agents, programs that answer questions or
do tasks with AI, could be far more useful if they could read that
information. There are three problems:

1. **Every system speaks its own language.** Salesforce calls a company's name
   `AccountName`, HubSpot calls it `name`. Dates, IDs and categories differ too.
2. **Getting the data out is hard work.** Each system has its own login method,
   its own rules for downloading data in pages, and its own limits on how
   fast you may ask.
3. **Not every agent should see everything.** A sales agent for India
   shouldn't read the US team's deals.

AgentBridge sits in the middle and solves all three:

- It **connects** to each business system and copies the records out.
- It **translates** every record into one standard format, the
  **Agent Data Model**, so a company looks the same whichever system it came from.
- It **keeps the copy up to date**. After the first full copy, it only fetches
  what has changed.
- It **answers agents' questions** with only the records they need, and only
  the ones they're allowed to see.

**An analogy:** think of AgentBridge as a multilingual librarian. Books arrive
from many publishers in many languages (the CRMs). The librarian translates
each one into a common language, files it on the shelves, keeps it current
when new editions arrive, and when a reader (an AI agent) asks a question,
hands over only the relevant pages that reader is allowed to read.

---

## How it works: the big picture

```mermaid
flowchart TB
    subgraph S1["1 · Business systems"]
        HS["HubSpot API"]
        SF["Salesforce API"]
        ZO["Zoho CRM API"]
        MEM["Sample data in code<br/>(MemoryConnector)"]
    end

    subgraph S2["2 · Connectors  ·  connectors/"]
        CLIENT["Client<br/>logs in, sends requests,<br/>handles retries and limits"]
        RES["Resource layer<br/>knows where each kind of data lives"]
        RAW["Raw CRM data<br/>still in the system's own format"]
    end

    subgraph S3["3 · Translation  ·  normalization/"]
        MAP["Mapper, one per system<br/>translates its field names"]
        SR["SourceRecord<br/>common terms, not yet checked"]
        ADM["Agent Data Model<br/>checked, one standard format"]
    end

    subgraph S4["4 · Sync  ·  ingestion/"]
        SYNC["Synchronizer<br/>first a full copy, then only changes"]
    end

    subgraph S5["5 · Storage  ·  storage/"]
        MEMSTORE["In-memory store"]
        PG["PostgreSQL database"]:::planned
        VEC["Search by meaning<br/>(retrieval/, wraps any store)"]
    end

    subgraph S6["6 · Access  ·  core/ and security/"]
        PERM["Permission check<br/>each agent sees only what it may"]
        BRIDGE["AgentBridge<br/>search · get_records · get"]
    end

    subgraph S7["7 · AI agents"]
        PY["Agents written in Python"]
        MCP["MCP server<br/>for any agent app"]
    end

    HS & SF & ZO --> CLIENT
    CLIENT --> RES --> RAW
    MEM --> RAW
    RAW --> MAP --> SR --> ADM --> SYNC
    SYNC --> MEMSTORE & PG & VEC
    MEMSTORE & PG & VEC --> PERM
    PERM --> BRIDGE
    BRIDGE --> PY
    BRIDGE --> MCP

    classDef planned stroke-dasharray: 6 4
```

<sub>Solid boxes are built and tested. Dashed boxes are planned (see the [roadmap](#roadmap)).</sub>

The diagram reads top to bottom:

| Layer | What it does, in plain words | Folder |
| --- | --- | --- |
| 1. Business systems | Where the company's data lives today. | outside AgentBridge |
| 2. Connectors | Log in to a system and download its records, page by page, exactly as the system sends them. | `connectors/` |
| 3. Translation | A mapper written for each system translates its field names. Shared code then checks the result and builds the one standard format, so that part never needs rewriting for a new system. | each connector's `mapper.py`, `normalization/` |
| 4. Sync | Run the whole copying process and remember where it stopped, so next time only changes are fetched. | `ingestion/` |
| 5. Storage | Keep the translated records so agents can search them quickly. | `storage/` |
| 6. Access | The front desk agents talk to, plus the lock that hides records an agent may not see. | `core/`, `security/` |
| 7. AI agents | The programs asking questions. | outside AgentBridge |

Each layer only talks to the layers next to it, so any one piece can be
swapped without touching the rest. You could add Zoho without changing
storage, or move storage to PostgreSQL without changing any connector.

---

## Step by step: what happens during a sync

A **sync** is AgentBridge copying the latest data from a business system. Here's
what happens, and which file does each step. The example uses a Salesforce
company. Every connector, including the built-in sample one, follows exactly
the same steps.

**Step 1. You tell AgentBridge which systems to connect to.**
`bridge.register(connector)` adds a connector to the list.
*File: `core/bridge.py`*

**Step 2. You start the sync.**
`await bridge.sync()` starts a sync for every connector at the same time, so a
slow system doesn't hold up the others.
*File: `core/bridge.py`*

**Step 3. The connector logs in.**
If the password or token is wrong, this connector stops with a clear
`AuthenticationError`, and the other connectors carry on.
*Files: `ingestion/synchronizer.py`, `connectors/base.py`*

**Step 4. AgentBridge checks its bookmark.**
For each kind of record (companies, contacts, deals...), it looks up when it
last synced. On the first sync there's no bookmark, so it fetches everything.
After that, it only asks for records changed since the bookmark.
*Files: `ingestion/synchronizer.py`, `storage/memory.py`*

**Step 5. The connector downloads the records.**
Each comes back in the system's own format, for example:

```json
{ "AccountId": "SF1001", "AccountName": "ABC Technologies", "Industry": "Technology" }
```

*File: the connector, e.g. `connectors/salesforce/resources.py`*

**Step 6. The system's mapper translates the field names.**
`AccountName` becomes `name`, and so on. The result is a `SourceRecord`: in
common terms, but not checked yet.
*File: the connector's mapper, e.g. `connectors/salesforce/mapper.py`*

**Step 7. Shared code checks it and builds the standard record.**
This step is the same for every system.

```json
{
  "id": "salesforce:company:SF1001",
  "source": "salesforce",
  "entity_type": "company",
  "data": { "name": "ABC Technologies", "industry": "Technology" },
  "raw_data": { "AccountId": "SF1001", "AccountName": "ABC Technologies", "Industry": "Technology" }
}
```

Nothing is thrown away. Fields with no standard equivalent go into
`custom_fields`, and the original record is kept in `raw_data`.
*Files: `normalization/transformer.py`, `normalization/models.py`*

**Step 8. Bad or deleted records are handled.**
If a record can't be translated (say, "employee count" says `"lots"`), it's
skipped and noted in the report instead of stopping the whole sync. If the
system says a record was deleted, AgentBridge deletes its copy too.
*File: `ingestion/synchronizer.py`*

**Step 9. Records are saved in batches.**
Records are saved 500 at a time, which is faster than one by one.
*Files: `ingestion/synchronizer.py`, `storage/memory.py`*

**Step 10. The bookmark moves forward.**
Only once a kind of record has synced completely is the bookmark updated. If
the sync is interrupted halfway, the next one starts from the same point, so
nothing is missed. The bookmark is never set later than the moment the sync
started, because a record copied early in a long sync may have changed since.
*File: `ingestion/synchronizer.py`*

**Step 11. You get a report.**
It says how many records each connector saved, deleted and skipped, and why.
If a connector failed, you get a `SyncError` after all the others have
finished.
*Files: `ingestion/synchronizer.py`, `core/exceptions.py`*

---

## Step by step: what happens when an agent asks a question

**Step 1. The agent asks.**
For example: `await bridge.search("customers interested in enterprise plans", principal=sales_agent_india)`.
The `principal` says who is asking. Structured questions use
`bridge.get_records("company", filters={"industry": "Technology"})` instead.
*File: `core/bridge.py`*

**Step 2. The question is packaged up.**
AgentBridge bundles the question, any filters, who's asking and how many
results are wanted into one query.
*Files: `core/bridge.py`, `storage/base.py`*

**Step 3. The store narrows things down.**
It keeps only records that belong to this organisation (the *tenant*), match
the requested kind of record (e.g. only deals), and match every filter
(e.g. industry = Technology).
*File: `storage/memory.py`*

**Step 4. The permission check removes what the agent may not see.**
A record tagged `sales-us` is invisible to an agent that only has the tag
`sales-india`. Untagged records are visible to everyone in the organisation.
*File: `security/permissions.py`*

**Step 5. Results are ranked.**
For a text question, records containing more of the question's words come
first. Small words such as "in" or "the" are ignored.
*File: `storage/memory.py`*

With search by meaning turned on, the question is also turned into a list of
numbers (an *embedding*) and compared with each record's, which were made when
the records were saved. Records close in meaning are found even when they
share no exact word with the question: "grocery retailer" finds Northwind
Foods, whose industry is Retail. The two rankings are then merged, so exact
names still come first. Only records that passed steps 3 and 4 are compared,
so meaning can never reveal a hidden record.
*Files: `retrieval/store.py`, `retrieval/embedders.py`*

**Step 6. The agent gets standard records back.**
Only the top results, never the whole database, and always in the standard
format, so the agent doesn't need to know which system they came from.

---

## What every file does

Every folder also has an `__init__.py` file. It marks the folder as a Python
package and lists the things that folder offers to the outside, like a
shop's front window.

### Project files

| File | What it does, in plain words |
| --- | --- |
| `README.md` | This guide. |
| `pyproject.toml` | The project's ID card: its name and version, the Python version it needs, the one library it always depends on (Pydantic), optional extras such as the HTTP library the HubSpot, Salesforce and Zoho connectors need and the MCP library the MCP server needs, the `agentbridge-mcp` command, and settings for the testing and code-checking tools. |
| `.gitignore` | Files git must never upload, such as passwords in `.env` files and temporary files. |

### `src/agentbridge/` (the package itself)

| File | What it does, in plain words |
| --- | --- |
| `__init__.py` | The front door. Lists what developers can use straight away: `AgentBridge`, `Record`, `Principal` and the error types. |
| `py.typed` | An empty marker that tells code editors this package describes its data types, so they can catch mistakes as you type. |

### `core/`: the control panel

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `bridge.py` | The one object developers use. You register connectors with it, start syncs, ask questions and close it when done. It hands the actual work to the other folders. `get_records(related_to=...)` finds the records that link to one record, such as a company's contacts. | `AgentBridge` with `register`, `sync`, `search`, `get_records`, `get`, `close` |
| `exceptions.py` | The list of named problems, so when something goes wrong the error says what kind of problem it is. For example, `AuthenticationError` means the system rejected the login and `RateLimitError` means the system says "slow down". | `AgentBridgeError` and its sub-types |

### `connectors/`: the plugs into each business system

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `base.py` | The job description every connector must meet: log in, download all records or only changed ones, fetch a single record, and tidy up at the end. A HubSpot or Salesforce connector fills in these steps for its own system. | `BaseConnector` |
| `memory.py` | A practice connector that reads records from lists written in code instead of a real system. Used for tests, demos and small internal datasets. | `MemoryConnector` |
| `registry.py` | The phone book of connectors. You can look a connector up by name (e.g. `"hubspot"`), and separately installed add-on packages can add their own connectors to it automatically. | `register_connector`, `get_connector_class`, `available_connectors` |
| `http.py` | The shared messenger for connectors that talk to web APIs. It retries when a system is briefly unavailable, waits out "slow down" answers, renews expired login tokens, keeps secrets out of error messages, and turns failures into AgentBridge's named errors. Salesforce and Zoho are built on it, and a new web connector only describes how its system differs. | `HttpClient`, `HttpConfig`, `StaticTokenAuth`, `OAuthTokenAuth` |

### `connectors/hubspot/`: the plug into HubSpot

Data passes through these files in order: `client.py` talks to HubSpot,
`resources.py` works out what to ask for, and `mapper.py` translates the answer.
`connector.py` ties them together. HubSpot support needs one extra library (HTTPX),
so people who don't use HubSpot don't have to install it.

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `auth.py` | Shows HubSpot who is asking, by attaching the access key to each request. It's kept separate so other login methods can be added later, and it keeps the key out of printouts. | `AccessTokenAuth`, `HubSpotAuth` |
| `client.py` | The messenger. It sends a request to HubSpot and copes with what can go wrong. See below. | `HubSpotClient`, `HubSpotConfig` |
| `resources.py` | The resource layer. It knows where HubSpot keeps each kind of data, and downloads companies, contacts, deals and activities (calls, emails, meetings, notes and tasks) page by page, along with how they link to each other and which were deleted. Everything comes back raw, in HubSpot's own format. | `HubSpotResources` |
| `mapper.py` | HubSpot's translator: `firstname` becomes `first_name`, `dealname` becomes `name`, and so on. Fields only your account has are kept as custom fields, and HubSpot's closed flags decide whether a deal is open, won or lost. | `HubSpotMapper` |
| `connector.py` | What a developer actually uses. It connects the pieces above to the rest of AgentBridge. | `HubSpotConnector` |

How the resource layer gets each kind of data:

| What it needs | How it gets it |
| --- | --- |
| Everything | HubSpot's list, one page of 100 at a time. |
| Only what changed since last time | HubSpot's search, oldest change first. It looks back 5 extra minutes, because HubSpot's search can lag slightly behind. Search stops at 10,000 results, so longer runs continue with a new search from where the last one ended. |
| Links between records (this contact works at that company) | A separate request for each page, because search results don't include them. |
| Deleted records | HubSpot's list of archived records, because search never shows them. A record only counts as deleted if it says so itself. |

How the messenger handles each situation:

| Situation | What it does |
| --- | --- |
| HubSpot is briefly unavailable, or the connection times out | Waits, then tries again, up to 3 more times, waiting longer each time. |
| "You're going too fast" (the short-term limit) | Waits as long as HubSpot asks, then tries again. If HubSpot doesn't say, it waits 10 seconds. |
| "You've used today's allowance" (the daily limit) | Stops immediately. The allowance only resets at midnight, so waiting is pointless. |
| HubSpot asks for a wait of over a minute | Stops and reports how long the wait would be, rather than freezing the sync. |
| The access key is wrong, or lacks permission | Stops immediately with a clear error. Trying again can't fix this. |
| A request that changes data fails with an unknown outcome | Doesn't repeat it, in case that does the same thing twice. |

### `connectors/salesforce/`: the plug into Salesforce

The same layout as HubSpot, with the messenger built on the shared `http.py`.
Install it with `pip install agentbridge[salesforce]`.

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `auth.py` | Logs in through a Salesforce connected app, with a refresh token or the client credentials flow, or uses an access token you already have. The login answer says which server the org lives on, and requests go there. | `refresh_token_auth`, `client_credentials_auth` |
| `client.py` | The messenger. It adds Salesforce's own ways to the shared one: its error format, and its daily API allowance, which it reports differently from other "slow down" answers and which waiting can't fix. | `SalesforceClient`, `SalesforceConfig` |
| `resources.py` | The resource layer. It asks for accounts, contacts, leads, opportunities, tasks and events with Salesforce's query language (SOQL), following Salesforce's pages until the last one. | `SalesforceResources` |
| `mapper.py` | Salesforce's translator: `AccountName` becomes `name`, `Title` becomes `job_title`, and so on. Leads become contacts marked `lifecycle_stage="lead"`, and Salesforce's own closed and won flags decide whether a deal is open, won or lost. | `SalesforceMapper` |
| `connector.py` | What a developer actually uses. | `SalesforceConnector` |

How the resource layer gets each kind of data:

| What it needs | How it gets it |
| --- | --- |
| Everything | Every record that isn't deleted. Leads that were converted are left out, because they live on as contacts. |
| Only what changed since last time | Records whose last-change time (`SystemModstamp`) is after the bookmark, looking back 5 extra minutes in case a slow save landed late. |
| Deleted records | They come with the changes: Salesforce's `queryAll` still returns deleted records, marked as deleted, while they're in the Recycle Bin (about 15 days). A lead that was converted is removed too. |
| One record by id | The first three characters of a Salesforce id say what it is (`001` an account, `00Q` a lead), so it knows where to look. |

### `connectors/zoho/`: the plug into Zoho CRM

The same layout again. Install it with `pip install agentbridge[zoho]`.

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `auth.py` | Logs in with a refresh token at the Zoho data centre the account lives in (US, EU, India, Australia, Japan, Canada, Saudi Arabia, UK or China), and gets a new access token before each one expires after an hour. | `refresh_token_auth`, `DATA_CENTERS` |
| `client.py` | The messenger, with Zoho's own ways added: its error format, its own word for the access key, and its empty answers when nothing has changed. | `ZohoClient`, `ZohoConfig` |
| `resources.py` | The resource layer. It downloads accounts, contacts, leads, deals, calls, meetings, tasks and notes page by page, along with which records were deleted. | `ZohoResources` |
| `mapper.py` | Zoho's translator: `Account_Name` becomes `name`, and so on. Zoho has no won or lost flag, so a stage name like "Closed Won" decides; you can list your own stage names instead. | `ZohoMapper` |
| `connector.py` | What a developer actually uses. | `ZohoCRMConnector` |

How the resource layer gets each kind of data:

| What it needs | How it gets it |
| --- | --- |
| Everything | Each module's list, 200 at a time. Zoho stops numbered pages at 2,000 records, so it follows the page tokens Zoho hands out instead. |
| Only what changed since last time | The same list, telling Zoho the bookmark time. Zoho only sends what changed, or says nothing has. |
| Deleted records | Zoho's list of deleted records for each module. Notes don't have one, so deleted notes stay until a full sync. |
| Leads and activities | Several Zoho modules share one kind of record, so their ids carry the module's name, e.g. `leads:123` or `calls:456`, and never clash. |

### `normalization/`: the translator

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `models.py` | The standard forms. There's one form per kind of record (company, contact, deal, activity) and one envelope that every record goes in: where it came from, when it changed and who may see it. These forms *are* the Agent Data Model. It also defines `SourceRecord`, the halfway stage between a system's own format and the standard forms. | `Record`, `CompanyData`, `ContactData`, `DealData`, `ActivityData`, `SourceRecord`, `register_entity_type` |
| `mapper.py` | The starting point for each system's translator, which turns its raw records into `SourceRecord`s. There's also a ready-made translator for data that already uses the standard field names, and a helper that turns a website address into a domain. | `Mapper`, `PassthroughMapper`, `domain_from_website` |
| `transformer.py` | The last step, shared by every system. It checks a `SourceRecord` against the standard form and builds the finished record. Anything without a standard field is kept as a custom field. | `to_record`, `MappingContext` |

### `ingestion/`: the courier that keeps data up to date

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `synchronizer.py` | Runs the copy. It drives steps 3 to 11 of the sync walkthrough above: log in, check the bookmark, download, translate, skip bad records, save in batches, move the bookmark and write the report. | `Synchronizer`, `SyncReport`, `ConnectorSyncResult` |

### `storage/`: the shelves

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `base.py` | The rules any storage must follow: save records, delete records, find one record, search, and remember sync bookmarks. A PostgreSQL version will follow the same rules. | `BaseStore`, `RecordQuery` |
| `memory.py` | Storage that keeps everything in the computer's memory, with simple keyword search. Fast and needs no setup, but everything is lost when the program stops. It's the default until the database version exists. | `InMemoryStore` |

### `retrieval/`: finding records by meaning

Keyword search only finds records that share the question's words. This folder
adds search by meaning on top of any store. It works with nothing extra
installed; `pip install agentbridge[vector]` adds numpy for speed and httpx for
embedding services.

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `store.py` | Wraps a store. When records are saved it turns them into embeddings, skipping records whose text hasn't changed. When a question comes in it lets the wrapped store apply filters and permissions first, then ranks what's left by meaning, by words, or both merged. If embedding a question fails, it falls back to words instead of failing the agent. | `VectorSearchStore`, `SearchMode` |
| `embedders.py` | Turns text into embeddings. The built-in one needs no AI model or internet: it matches different forms of a word ("subscription", "subscriptions") and small typos, but not synonyms. Any other embedder can be plugged in. | `Embedder`, `HashingEmbedder` |
| `http_embedder.py` | Gets embeddings from any service that works like OpenAI's embeddings API, including ones you run yourself (Ollama, vLLM, LM Studio), so text can stay on your own machines. These understand synonyms. | `OpenAICompatibleEmbedder` |
| `index.py` | Keeps one embedding per record and finds those closest to a question's. The in-memory version compares exactly and is fast enough for tens of thousands of records. | `VectorIndex`, `InMemoryVectorIndex`, `IndexEntry` |
| `text.py` | Writes a record as labelled lines ("industry: Technology") to be embedded, leaving out ids and links, which are noise to a model. | `record_text` |

### `security/`: the lock

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `permissions.py` | Decides who may see what. Records can carry tags (e.g. `sales-us`), and so can agents. An agent sees untagged records plus records sharing at least one of its tags. | `Principal`, `can_read` |

### `mcp_server/`: the front door for agent apps

MCP (Model Context Protocol) is a standard way for AI apps to discover and use
tools. This folder lets any MCP-capable agent app read AgentBridge's records,
whatever language it's written in. It needs one extra library:
`pip install agentbridge[mcp]`.

| File | What it does, in plain words | Main pieces |
| --- | --- | --- |
| `server.py` | Offers agents five tools (below), all read-only. Every request runs as a principal, so the lock in `security/` applies to everything an agent sees. Records come back in the standard format without the system's raw data, lists are capped, and long texts in lists are shortened. It also keeps the data fresh: a full copy when the server starts, then only changes every few minutes, in the background so agents can start asking straight away. | `create_server`, `SyncRunner`, `serve` |
| `config.py` | Reads the settings file: who the server answers as, which systems to connect, and how often to sync. Passwords and tokens stay out of the file: `${NAME}` is replaced by the environment variable `NAME`. | `load_config`, `ServerConfig` |
| `cli.py` | The `agentbridge-mcp` command that starts the server from a settings file. It refuses to listen beyond this machine unless told to, because the network version has no login of its own. | `main` |
| `__main__.py` | Lets `python -m agentbridge.mcp_server` work the same as the command. | |

The tools an agent sees:

| Tool | What it's for |
| --- | --- |
| `describe_data` | What's available: the connected systems, the kinds of records and their fields, and when the data was last refreshed. Agents are told to start here. |
| `search_records` | Questions in words, e.g. "customers interested in the enterprise plan", most relevant first. |
| `get_records` | Exact values, e.g. every open deal, or companies in India. |
| `get_record` | One record in full, by its id. |
| `get_related_records` | Following links both ways, e.g. from a company to its contacts, deals and activities. |

### `tests/`: automatic checks that everything works

Running `pytest` runs every check in a few seconds, with no internet connection
or CRM account needed. Any change that breaks something is caught
immediately.

| File | What it checks |
| --- | --- |
| `sample_data.py` | Not a test: fake CRM data used by the tests (3 companies, 1 contact, 1 deal). |
| `conftest.py` | Not a test: shared setup that gives each test a ready-to-use AgentBridge loaded with the sample data. |
| `connectors/test_registry.py` | Connectors can be found by name, duplicates are refused, incomplete connectors are rejected, and the sample connector downloads correctly. |
| `connectors/hubspot/test_client.py` | The HubSpot messenger builds the right addresses, sends the access key, keeps it out of error messages, retries only when it should, obeys rate limits, and that AgentBridge still works without the HubSpot extra installed. A stand-in replaces HubSpot's servers. |
| `connectors/hubspot/test_connector.py` | Downloads work across many pages, changes and deletions are found, the 10,000 result limit is handled, links are kept, and a full sync followed by an update works through AgentBridge. A stand-in replaces HubSpot and refuses what HubSpot's documentation says it would refuse. |
| `connectors/hubspot/test_mapper.py` | HubSpot's companies, contacts, deals and all five activity types become the right standard records, deals are correctly open, won or lost, custom fields are kept, and archived records are marked as deleted. |
| `connectors/hubspot/fixtures/` | Not tests: sample HubSpot records and error responses, written by hand from HubSpot's documentation. |
| `connectors/test_http.py` | The shared messenger retries only when it should, obeys rate limits, gets and renews login tokens (including Zoho's habit of reporting a failed login as a success), keeps secrets out of messages, and refuses unencrypted addresses. |
| `connectors/salesforce/test_salesforce.py` | Against a stand-in Salesforce that answers queries page by page: every object is read, changes and deletions are found, converted leads are removed, records are translated correctly, expired logins are renewed, the daily API limit stops the sync, and a full sync followed by an update works through AgentBridge. |
| `connectors/zoho/test_zoho.py` | Against a stand-in Zoho CRM that refuses what Zoho would: paging past 2,000 records works, changes and deletions are found, ids with module names round-trip, every activity type is translated, data centres are respected, and a full sync followed by an update works through AgentBridge. |
| `normalization/test_models.py` | Standard forms accept valid data, reject wrong data, survive saving and loading unchanged, and new kinds of records can be added. |
| `normalization/test_mapper.py` | A Salesforce-style record goes through the whole translation correctly, including links to other records and access tags, and translation errors are reported clearly. |
| `ingestion/test_sync.py` | First sync copies everything, later syncs fetch only changes, deletions are applied, bad records are skipped, one broken connector doesn't stop the others, and two organisations sharing storage never see each other's data. |
| `retrieval/test_queries.py` | Filters, keyword search and ranking work, agents only see records they're allowed to, and links between records can be followed both ways. |
| `retrieval/test_vector_search.py` | Search by meaning finds what keyword search misses while exact matches stay on top, never shows records an agent may not see or that fail a filter, re-embeds only changed records, saves nothing when embedding fails, falls back to words when the embedder is down, forgets deleted records, and talks correctly to a stand-in embeddings service. |
| `mcp_server/test_server.py` | Real MCP sessions against the server: the five tools are offered as read-only and described for agents, search, filters and links work, tagged records stay hidden from agents without the tag, results are capped, sync failures are reported without leaking internals, settings files (including search by meaning) are checked, the command refuses to serve the network unless told to, and the whole thing works end to end when an agent app starts it as a separate program. |

---

## Glossary

| Term | Meaning |
| --- | --- |
| **AI agent** | A program that uses AI to answer questions or carry out tasks. |
| **Connector** | The piece that logs in to one business system and downloads its data. |
| **Record** | One item of data: one company, one contact, one deal. |
| **Entity type** | The kind of record: `company`, `contact`, `deal`, `activity`, or a custom one such as `ticket`. |
| **Agent Data Model (ADM)** | The single standard format every record is translated into. |
| **Mapper** | The translator from a system's own format into the ADM. |
| **Raw data** | The original record exactly as the system sent it, kept alongside the translation. |
| **Custom fields** | Fields a company added to its own CRM that have no standard equivalent. Kept, not discarded. |
| **Sync** | Copying data from a system into AgentBridge. A *full* sync copies everything; an *incremental* sync copies only what changed. |
| **Cursor (bookmark)** | The note of when the last sync's newest change happened, so the next sync knows where to start. |
| **Store** | Where translated records are kept. |
| **Tenant** | One organisation using AgentBridge. Different tenants' data never mixes, even in shared storage. |
| **Principal** | Who is asking: an agent, or the person it acts for. |
| **Access tags** | Labels on records and principals that decide who can see what. |
| **Embedding** | A list of numbers standing for what a text means. Texts with similar meanings get similar numbers, which is how search by meaning works. |
| **Embedder** | The piece that makes embeddings: a built-in one, or an AI model reached over the network. |
| **MCP** | Model Context Protocol, a standard way for AI apps to discover and use tools. AgentBridge offers an MCP server so agents in any language can use it. |

---

## For developers

### Quick start

```python
import asyncio

from agentbridge import AgentBridge
from agentbridge.connectors import MemoryConnector


async def main() -> None:
    async with AgentBridge() as bridge:
        bridge.register(
            MemoryConnector(
                {
                    "company": [
                        {"id": "c1", "name": "ABC Technologies", "industry": "Technology"},
                    ],
                    "contact": [
                        {
                            "id": "p1",
                            "first_name": "Asha",
                            "notes": "Interested in the enterprise subscription",
                            "relationships": [
                                {"kind": "works_at", "entity_type": "company", "id": "c1"}
                            ],
                        },
                    ],
                }
            )
        )

        await bridge.sync()

        tech = await bridge.get_records("company", filters={"industry": "Technology"})
        leads = await bridge.search("customers interested in enterprise subscriptions")
        print(tech[0].data.name, leads[0].data.first_name)


asyncio.run(main())
```

`MemoryConnector` serves records from Python dicts. To use a CRM instead, install
its extra (`hubspot`, `salesforce` or `zoho`) and register its connector. None of
them has been run against a live account yet:

```python
from agentbridge.connectors.hubspot import HubSpotConnector
from agentbridge.connectors.salesforce import SalesforceConnector
from agentbridge.connectors.zoho import ZohoCRMConnector

bridge.register(
    HubSpotConnector(
        access_token="YOUR_PRIVATE_APP_TOKEN",
        extra_properties={"contacts": ["favourite_colour"]},  # optional, your custom properties
    )
)
bridge.register(
    SalesforceConnector(
        client_id="CONNECTED_APP_CONSUMER_KEY",
        client_secret="CONNECTED_APP_CONSUMER_SECRET",
        refresh_token="REFRESH_TOKEN",
        extra_fields={"Account": ["Tier__c"]},  # optional, your custom fields
    )
)
bridge.register(
    ZohoCRMConnector(
        client_id="1000.CLIENT_ID",
        client_secret="CLIENT_SECRET",
        refresh_token="1000.REFRESH_TOKEN",
        data_center="in",  # where the Zoho account lives: com, eu, in, com.au, jp, ...
    )
)
```

Read secrets from the environment or a secrets manager rather than writing them
into code.

### The Agent Data Model

Every record has the same envelope, whichever system it came from:

```json
{
  "id": "hubspot:company:1001",
  "source": "hubspot",
  "connection": "hubspot",
  "source_id": "1001",
  "entity_type": "company",
  "data": {"name": "ABC Technologies", "industry": "Technology", "custom_fields": {}},
  "relationships": [{"kind": "parent_of", "target_id": "hubspot:company:1002"}],
  "metadata": {"tenant_id": "default", "source_updated_at": "...", "synced_at": "...", "access_tags": []},
  "raw_data": {}
}
```

`data` is typed per entity type (`CompanyData`, `ContactData`, `DealData`,
`ActivityData`). Source fields with no common equivalent are kept in
`custom_fields`, and the untouched source payload in `raw_data`. New entity
types (tickets, invoices, employees, ...) can be added with
`@register_entity_type("ticket")`. Unregistered types still work, using
`GenericData`.

`id` is built from the *connection* name, not the system name, so the same
system can be connected twice (e.g. two HubSpot portals) by passing
`name="hubspot-eu"` to the connector.

### Writing a connector

Data flows in one direction, and a new system only has to supply the first two
stages:

```text
API -> connector.fetch() -> raw dict -> Mapper.map() -> SourceRecord -> to_record() -> Record
```

A connector fetches; its mapper translates. Keeping the two apart means field
mapping can be customised (`MyConnector(mapper=MyMapper())`) without touching
API code. Fetching is a single `fetch(entity_type)` method rather than one per
entity, so non-CRM sources (ERP, HR, ticketing) fit the same interface. A record
that can't be mapped is skipped and reported, without stopping the sync.

```python
from agentbridge.connectors import BaseConnector, register_connector
from agentbridge.normalization import Mapper, SourceRecord


class AcmeMapper(Mapper):
    def map_company(self, raw: dict) -> SourceRecord:
        return SourceRecord(
            entity_type="company",
            source_id=raw["AccountId"],
            fields={"name": raw["AccountName"]},
            payload=raw,
        )


@register_connector
class AcmeConnector(BaseConnector):
    source = "acme"
    entity_types = ("company",)

    def default_mapper(self) -> Mapper:
        return AcmeMapper()

    async def authenticate(self) -> None: ...

    async def fetch(self, entity_type, *, since=None):
        # Page through the API, yielding each record as a raw dict
        yield {"AccountId": "1", "AccountName": "ABC Technologies"}

    async def fetch_one(self, entity_type, source_id): ...
```

For a system with a web API, build the client on `agentbridge.connectors.http`
and override only what the API does differently; retries, rate limits, token
renewal and error handling come with it:

```python
from agentbridge.connectors.http import HttpClient, HttpConfig, OAuthTokenAuth


class AcmeClient(HttpClient):
    vendor = "Acme"

    def _describe_error(self, body):
        # (code, message, correlation id) from Acme's error format
        return body.get("error_code"), body.get("detail"), body.get("trace_id")


client = AcmeClient(
    OAuthTokenAuth(
        "https://login.acme.example/token",
        {"grant_type": "client_credentials", "client_id": "...", "client_secret": "..."},
    ),
    config=HttpConfig(base_url="https://api.acme.example"),
)
```

A connector in a separate package registers itself through an entry point, so
AgentBridge itself needs no changes:

```toml
[project.entry-points."agentbridge.connectors"]
acme = "agentbridge_acme:AcmeConnector"
```

### Searching by meaning

Give `AgentBridge` an embedder and `search` finds records by meaning as well as
by their words. Records are embedded as they're synced, and only again when
their text changes:

```python
from agentbridge.retrieval import HashingEmbedder

bridge = AgentBridge(embedder=HashingEmbedder())        # no model, no network
await bridge.search("grocery retailer")                 # finds "Northwind Foods, Retail"
```

The built-in `HashingEmbedder` matches word forms and typos but not synonyms.
For real understanding, use an embedding model through any OpenAI-compatible
API (`pip install agentbridge[vector]`), hosted or on your own machine:

```python
from agentbridge.retrieval.http_embedder import OpenAICompatibleEmbedder

embedder = OpenAICompatibleEmbedder("text-embedding-3-small", api_key=os.environ["OPENAI_API_KEY"])
embedder = OpenAICompatibleEmbedder("nomic-embed-text", base_url="http://localhost:11434/v1")
bridge = AgentBridge(embedder=embedder, search_mode="hybrid")
```

`search_mode` is `hybrid` (the default: meaning and words merged, so exact
names and ids still win), `semantic` (meaning only) or `keyword`. For more
control, wrap a store yourself with
`VectorSearchStore(store, embedder, min_similarity=0.3)`, and after switching
embedders on a store that already holds records, call
`await store.reindex(tenant_id=...)`.

Filters and access tags are applied before anything is ranked, so search by
meaning only ever compares records the asker may read. Any `Embedder` (an
object with `name`, `dimensions` and an async `embed`) can be plugged in, and
the `VectorIndex` interface lets the in-memory index be swapped for a vector
database.

### Connecting an agent app over MCP

Install the server with the connectors you need, e.g.
`pip install "agentbridge[mcp,salesforce]"`, and write a settings file,
`agentbridge.toml`:

```toml
name = "AgentBridge"
tenant_id = "acme"

[principal]                    # every request runs as this; required
id = "sales-agent-india"
tags = ["territory:india"]     # sees untagged records plus records with these tags

[sync]
on_start = true                # copy everything when the server starts
interval_minutes = 15          # then fetch changes this often; 0 means only at start

[[connectors]]
type = "salesforce"
client_id = "${SF_CLIENT_ID}"  # ${NAME} is read from the environment variable NAME
client_secret = "${SF_CLIENT_SECRET}"
refresh_token = "${SF_REFRESH_TOKEN}"

[[connectors]]
type = "zoho_crm"
client_id = "${ZOHO_CLIENT_ID}"
client_secret = "${ZOHO_CLIENT_SECRET}"
refresh_token = "${ZOHO_REFRESH_TOKEN}"
data_center = "in"
```

Every key of a `[[connectors]]` entry except `type` is passed to that
connector, so the options are the ones shown in the quick start.

To let agents search by meaning, add a `[search]` table. Keys other than
`embedder`, `mode` and `min_similarity` are passed to the embedder:

```toml
[search]
embedder = "openai-compatible"   # or "hashing", which needs no model
model = "text-embedding-3-small"
api_key = "${OPENAI_API_KEY}"
mode = "hybrid"                  # or "semantic" or "keyword"
```

`describe_data` tells agents which kind of search they're getting.

Most desktop agent apps start MCP servers themselves and talk to them over
stdio. Add an entry like this to the app's MCP settings, with the secrets in
`env`:

```json
{
  "mcpServers": {
    "agentbridge": {
      "command": "agentbridge-mcp",
      "args": ["C:/path/to/agentbridge.toml"],
      "env": {
        "SF_CLIENT_ID": "...",
        "SF_CLIENT_SECRET": "...",
        "SF_REFRESH_TOKEN": "..."
      }
    }
  }
}
```

To serve over HTTP instead, run
`agentbridge-mcp agentbridge.toml --transport streamable-http --port 8000` and
point the agent app at `http://127.0.0.1:8000/mcp`. The HTTP server has no login
of its own, so it only listens on this machine unless you pass `--allow-remote`;
only do that behind a proxy that authenticates callers.

From Python, build the server around an `AgentBridge` you've set up. To serve
several agents with different permissions from one HTTP server, pass a function
as `principal`; it receives each request's context and returns who is asking:

```python
from agentbridge.mcp_server import SyncRunner, create_server, serve

sync = SyncRunner(bridge, interval=timedelta(minutes=15))
server = create_server(bridge, principal=Principal(id="support-agent"), sync=sync)
await serve(server, bridge, sync=sync, transport="stdio")
```

### Access control

Records can carry `access_tags`, and principals carry `tags`. An untagged
record is visible to everyone in the tenant; a tagged record only to principals
sharing one of its tags:

```python
agent = Principal(id="sales-agent-india", tags=frozenset({"territory:india"}))
await bridge.search("open enterprise deals", principal=agent)
```

Calls without a principal are treated as trusted code and see everything.
Anything that exposes data to agents must pass a principal. The rule is simple
enough for a database backend to apply inside its own query (e.g. a SQL
array-overlap condition) instead of filtering afterwards.

### Design principles

- **Modular.** Connectors, mapping, storage and retrieval are separate and can
  be used on their own.
- **No forced infrastructure.** No Celery, Redis or vector database is required,
  even for search by meaning. The core depends only on Pydantic.
- **Structured and semantic queries.** Exact filters for structured questions,
  search by meaning and words for fuzzy ones.
- **LLM-agnostic.** AgentBridge provides data. It doesn't call models or
  decide how agents reason.
- **Retrieve, don't dump.** Agents fetch the records they need, never the whole
  dataset.

### Development

```bash
python -m venv .venv
.venv/Scripts/activate      # Windows; on macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
pytest
ruff check .
mypy src
```

---

## Roadmap

| Phase | Deliverable | Status |
| --- | --- | --- |
| 1 | Core framework and connector interfaces | Done |
| 2 | HubSpot connector | Built and tested offline; not yet run against a live account |
| 3 | Agent Data Model | Done |
| 4 | Initial and incremental synchronization | Basic version done; retries, rate limits and webhooks to come |
| 5 | PostgreSQL storage | |
| 6 | Retrieval engine | Keyword search in `InMemoryStore`, combined with search by meaning (phase 9) |
| 7 | MCP server | Done: five read-only tools over stdio or HTTP, with background sync |
| 8 | Salesforce connector | Built and tested offline; not yet run against a live org |
| 9 | Vector search | Done: hybrid search over any store with a built-in or API embedder; in-memory index, vector database to come |
| 10 | Zoho and other connectors | Zoho CRM built and tested offline; shared web API client ready for more |
