import types
import json
import yaml
from squire_overlay.onboarding import section


def test_pilot_bootstrap_replaces_obsolete_sales_facts_and_hook(scope):
    from squire_overlay.bootstrap import prepare
    (scope.home/'config.yaml').write_text(yaml.safe_dump({'hooks':{'pre_llm_call':'old-concierge'},'memory':{'provider':'hindsight'}}))
    (scope.home/'SOUL.md').write_text('Existing owner identity')
    prepare()
    assert yaml.safe_load((scope.home/'config.yaml').read_text())['hooks']=={}
    assert (scope.home/'SOUL.md').read_text()=='Existing owner identity'
    facts=(scope.home/'skills/concierge/state-machine.yaml').read_text()
    assert '$5/month' not in facts and '$10/month' not in facts
    assert 'first accepted' in facts and 'in-flight' in facts
    assert json.loads((scope.home/'.squire/concierge-state.json').read_text())['state']=='complete'


def test_bootstrap_drops_only_the_verbatim_stop_early_sentence(scope):
    from squire_overlay.bootstrap import prepare,STOP_EARLY
    soul=scope.home/'SOUL.md'
    soul.write_text('## Judgement\n\n'+STOP_EARLY+'Admit mistakes.\n')
    prepare()
    assert soul.read_text()=='## Judgement\n\nAdmit mistakes.\n'
    assert yaml.safe_load((scope.home/'config.yaml').read_text())['agent']['gateway_timeout']==1800
    customised='When a task is bigger than one message, do the first useful chunk and report back to me.\n'
    soul.write_text(customised);prepare()
    assert soul.read_text()==customised


def test_founder_policy_preserves_nontrial_identity(monkeypatch):
    monkeypatch.setenv('SQUIRE_RESTORED_HOME','true')
    assert 'no trial expiry' in section()
    assert 'do not restart onboarding' in section()


def test_actual_hermes_puts_policy_and_rules_in_the_cached_system_prompt(hermes,scope):
    from hermes_cli.lifecycle import invoke_hook
    from hermes_cli.plugins import render_system_prompt_sections
    sections={item.id:item.content for item in render_system_prompt_sections({})}
    assert 'no published paid pilot subscription' in sections['squire-pilot']
    assert 'Connected services' in sections['squire-connections']
    # Nothing static is appended to each user message any more.
    assert not any(invoke_hook('pre_llm_call',platform='squire',session_id='owner-session',user_message='How much does it cost?'))
    from hermes_cli.config import load_config
    from agent.agent_init import _apply_agent_section
    from agent.system_prompt import platform_hint
    config=load_config()
    # Real Hermes path: config -> agent._platform_hint_overrides -> system-prompt hint for "squire".
    agent=types.SimpleNamespace(platform='squire',run_budget_seconds=None)
    _apply_agent_section(agent,config)
    assert 'Finish the whole task' in platform_hint(agent)
    assert config['agent'].get('intent_ack_continuation','auto')=='auto' and config['agent']['budget_warning_ratio']==0.8
    assert config['agent']['gateway_notify_interval']==120
