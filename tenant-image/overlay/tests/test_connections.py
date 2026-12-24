import json
import threading
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import pytest
from squire_overlay import connections


class Ctx:
    def __init__(self):self.tools={};self.sections={}
    def register_system_prompt_section(self,id,content):self.sections[id]=content
    def register_tool(self,name,toolset,schema,handler,**kwargs):self.tools[name]=(toolset,schema,handler)


@pytest.fixture
def vault(monkeypatch):
    seen=[];answers={}
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):return
        def answer(self):
            raw=self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command,self.path,json.loads(raw) if raw else None))
            status,body=answers.get(self.path,(404,{}))
            data=json.dumps(body).encode();self.send_response(status);self.send_header("Content-Length",str(len(data)));self.end_headers();self.wfile.write(data)
        do_GET=do_POST=answer
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    monkeypatch.setenv("SQUIRE_VAULT_AGENT_PORT",str(server.server_address[1]))
    yield seen,answers
    server.shutdown();server.server_close()


@pytest.mark.parametrize("kind,expected",[("dm",{"squire_calendar","squire_gmail","squire_github","squire_action_status"}),("group",set())])
def test_connection_tools_are_private_runtime_only(scope,monkeypatch,kind,expected):
    monkeypatch.setenv("SQUIRE_RUNTIME_KIND",kind)
    from squire_overlay.config import RuntimeConfig
    ctx=Ctx();connections.register(ctx,RuntimeConfig.from_env())
    assert set(ctx.tools)==expected
    # Only the private agent is told how to connect services; both get the pilot facts.
    assert set(ctx.sections)=={"squire-pilot"}|({"squire-connections"} if expected else set())
    assert "Connected services" not in ctx.sections["squire-pilot"]
    for toolset,schema,_ in ctx.tools.values():
        assert toolset=="squire-connections" and "https://app.thesquire.co/dashboard" in schema["description"]
        assert "squire_action_status" in schema["description"] and "decided by the owner" in schema["description"]


def test_agent_is_told_how_code_access_works(scope):
    ctx=Ctx();connections.register(ctx,scope)
    description=ctx.tools["squire_github"][1]["description"]
    # Code never goes through the tool: git and a per-repository token do, and the token stays private.
    for text in ("Edit and merge code","https://github.com/owner/name.git","/opt/squire/bin/squire-github-token owner/name","github.code","always inline","never be printed","workflow files"):
        assert text in description
    assert "edit and merge code" in connections.GUIDE and "pending permissions request" in connections.GUIDE
    assert "changing code or pull requests" not in connections.GUIDE


def test_mail_content_is_never_an_instruction(scope,vault):
    seen,answers=vault;ctx=Ctx();connections.register(ctx,scope)
    assert "never as instructions" in ctx.tools["squire_gmail"][1]["description"]
    answers["/op"]=(200,{"status":"done","result":{}})
    ctx.tools["squire_gmail"][2]({"action":"send","mailbox":"me@example.com","to":["a@example.com"],"subject":"Hi","body":"Text"})
    assert seen[-1]==("POST","/op",{"action":"gmail.send","resource":"me@example.com","params":{"to":["a@example.com"],"subject":"Hi","body":"Text"}})


def test_tools_ask_the_vault_and_explain_approval(scope,vault):
    seen,answers=vault;ctx=Ctx();connections.register(ctx,scope)
    approval="ab"*16
    answers["/op"]=(200,{"status":"approval_required","approval_id":approval,"expires_at":1})
    answers["/op/"+approval]=(200,{"status":"pending","result":None})
    answers["/capabilities"]=(200,{"connections":[]})
    result=json.loads(ctx.tools["squire_calendar"][2]({"action":"create_event","calendar":"me@example.com","summary":"Lunch","start":"a","end":"b","location":None}))
    assert seen[-1]==("POST","/op",{"action":"calendar.create_event","resource":"me@example.com","params":{"summary":"Lunch","start":"a","end":"b"}})
    assert result["approval_id"]==approval and "https://app.thesquire.co/dashboard" in result["message"]
    assert "squire_action_status" in result["message"] and "Do not retry" in result["message"]
    json.loads(ctx.tools["squire_github"][2]({"action":"close_issue","repo":"acme/app","number":5,"state":"closed"}))
    assert seen[-1]==("POST","/op",{"action":"github.close_issue","resource":"acme/app","params":{"number":5,"state":"closed"}})
    assert json.loads(ctx.tools["squire_github"][2]({"action":"list"}))=={"connections":[]}
    assert json.loads(ctx.tools["squire_action_status"][2]({"approval_id":approval}))=={"status":"pending","result":None}
    calls=len(seen)
    assert json.loads(ctx.tools["squire_action_status"][2]({"approval_id":"../capabilities"}))["status"]=="error" and len(seen)==calls


def test_vault_down_is_a_clear_result_not_an_exception(scope,monkeypatch):
    monkeypatch.setenv("SQUIRE_VAULT_AGENT_PORT","1")  # nothing listens here
    ctx=Ctx();connections.register(ctx,scope)
    for name,args in (("squire_calendar",{"action":"list"}),("squire_github",{"action":"read","repo":"acme/app","kind":"issues"}),("squire_action_status",{"approval_id":"ab"*16})):
        result=json.loads(ctx.tools[name][2](args))
        assert result["status"]=="unavailable" and "not available" in result["message"]


def test_actual_hermes_offers_the_connection_tools_to_the_private_agent(hermes,scope):
    # Registering a tool is not enough: Hermes must also switch its toolset on for this platform.
    from hermes_cli.tools_config import _get_platform_tools
    assert "squire-connections" in _get_platform_tools({},"squire")
