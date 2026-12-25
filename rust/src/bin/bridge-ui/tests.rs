use super::*;
use bridge::templates::Catalog;
use std::fs;

fn defaults_yaml() -> String {
    Catalog::global().export_flat_yaml()
}

fn channel_ids(c: &Contact) -> Vec<&str> {
    c.channels.iter().map(|ch| ch.id.as_str()).collect()
}

fn preview() -> Result<(tempfile::TempDir, Files, Panel)> {
    let dir = tempfile::tempdir()?;
    let config = dir.path().join("demo.yaml");
    let templates = dir.path().join("templates.yaml");
    fs::write(&config, include_str!("../../../tests/fixtures/demo.yaml"))?;
    fs::write(&templates, defaults_yaml())?;
    let files = Files {
        config,
        runtime: None,
        templates: Some(templates),
    };
    let mut panel = Panel::default();
    panel.reload(&files)?;
    Ok((dir, files, panel))
}

#[test]
fn contacts_own_their_channels_exclusively() -> Result<()> {
    let (_dir, _, panel) = preview()?;
    let cfg = panel.config.unwrap();
    assert_eq!(cfg.contacts.len(), 5);
    assert_eq!(channel_ids(&cfg.contacts[0]), ["wxid_fixture_peer", "ilink:demo:peer"]);
    assert_eq!(cfg.contacts[0].name, "甲");
    assert_eq!(channel_ids(&cfg.contacts[1]), ["ilink:other:peer"]);
    assert_eq!(channel_ids(&cfg.contacts[2]), ["wecom:operator"]);
    assert!(cfg.contacts[3].is_group() && cfg.contacts[4].is_group());
    Ok(())
}

#[test]
fn group_channel_cannot_delete_or_switch_to_other_contact() -> Result<()> {
    use enroll::Event;
    let (_dir, files, mut panel) = preview()?;
    panel.apply(Action::Select(0, "10001@chatroom".into()), &files)?;
    assert!(panel.contact().is_group());
    let selected = panel.selected.clone();
    panel.apply(Action::Link(Event::Select("ilink:demo:peer".into())), &files)?;
    panel.apply(Action::Link(Event::Delete), &files)?;
    assert_eq!(panel.selected, selected);
    assert!(!panel.config_dirty());
    Ok(())
}

#[test]
fn access_mode_and_merge_visibility_follow_the_channel_configuration() -> Result<()> {
    let (_dir, files, mut p) = editable_panel()?;
    let wx = "wxid_fixture_peer";
    p.apply(Action::Select(0, wx.into()), &files)?;
    let cfg = p.config.as_ref().unwrap();
    for id in [wx, "10001@chatroom"] {
        let platform = cfg.channel(id).unwrap().1.platform;
        assert_eq!(platform, Platform::WeChat);
        assert!(platform.is_read_only());
    }
    assert!(!Platform::ILink.is_read_only());
    assert!(
        !cfg.channel("10001@chatroom")
            .unwrap()
            .1
            .show_merge(true)
    );
    p.change(Field::Notifications(wx.into(), true), String::new());
    assert!(!p.config_dirty());
    for enabled in [true, false] {
        p.change(Field::BindCodex(wx.into(), enabled), String::new());
        p.apply(Action::Save, &files)?;
        let cfg = p.config.as_ref().unwrap();
        let ch = cfg.channel(wx).unwrap().1;
        assert_eq!(ch.show_merge(false), !enabled);
        assert!(ch.merge_enabled);
        assert_eq!(ch.merge_into, "ilink:demo:peer");
        assert!(ch.reply_to.is_empty());
    }
    Ok(())
}

#[test]
fn a_new_independent_chat_does_not_display_the_merge_targets_binding() -> Result<()> {
    let (dir, files, mut panel) = editable_panel()?;
    fs::create_dir_all(dir.path().join("state"))?;
    fs::write(
        dir.path().join("state/sessions.json"),
        r#"{"account":"wxid_fixture_host","sessions":{"ilink:demo:peer":"native-ilink"}}"#,
    )?;
    panel.reload(&files)?;
    let id = "wxid_fixture_peer";
    panel.apply(Action::Select(0, id.into()), &files)?;
    panel.change(Field::BindCodex(id.into(), true), String::new());
    let ch = panel
        .settings
        .as_ref()
        .unwrap()
        .config
        .channel(id)
        .unwrap()
        .1;
    assert!(ch.session.enabled);
    assert_eq!(panel.bindings[&ch.merge_into], "native-ilink");
    assert!(!panel.bindings.contains_key(&ch.id));
    Ok(())
}

#[test]
fn group_destinations_keep_existing_selections_and_disambiguate_names() -> Result<()> {
    let (_dir, _, mut p) = preview()?;
    let cfg = &mut p.settings.as_mut().unwrap().config;
    cfg.contacts[1].name = cfg.contacts[0].name.clone();
    let target = cfg.wechat.group_reply_to.clone();
    let choices = p.outlets(&[&target]);
    assert_eq!(choices.len(), 3);
    assert_ne!(choices[0].1, choices[1].1);
    assert_eq!(choices[2].0, "wecom:group:ops");
    assert_eq!(p.outlets(&[]).len(), 2);
    Ok(())
}

#[test]
fn virtual_channel_edits_are_separate_from_contact_settings() -> Result<()> {
    let (_dir, files, mut p) = editable_panel()?;
    let contacts = p.settings.as_ref().unwrap().config.contacts.clone();
    p.apply(Action::Page(VIRTUAL), &files)?;
    assert_eq!(p.selected_id(), Some(bridge::model::VIRTUAL_BRIEFING));
    p.change(
        Field::VirtualIcon(bridge::model::VIRTUAL_BRIEFING.into()),
        "📰".into(),
    );
    p.change(
        Field::VirtualCcTo(bridge::model::VIRTUAL_BRIEFING.into()),
        "ilink:other:peer".into(),
    );
    p.change(
        Field::VirtualDailyTime(bridge::model::VIRTUAL_BRIEFING.into()),
        "20:30".into(),
    );
    p.change(
        Field::BaseInstructions(bridge::model::VIRTUAL_BRIEFING.into()),
        "只生成当天简报".into(),
    );
    let preview = p.prompt_preview()?;
    assert_eq!(preview, "只生成当天简报");
    p.apply(Action::Save, &files)?;
    assert_eq!(p.prompt_preview()?, preview);
    let cfg = p.config.as_ref().unwrap();
    let vc = cfg.virtual_channel(bridge::model::VIRTUAL_BRIEFING).unwrap();
    assert_eq!(vc.icon, "📰");
    assert_eq!(vc.display_icon(), "📰");
    assert_eq!(vc.cc_to, "ilink:other:peer");
    assert_eq!(
        vc.trigger,
        bridge::model::TriggerConfig::Daily {
            time: "20:30".into()
        }
    );
    assert_eq!(contacts, p.settings.as_ref().unwrap().config.contacts);
    Ok(())
}

#[test]
fn search_and_switch_channels_keep_the_matching_contact() -> Result<()> {
    let (_dir, files, mut panel) = preview()?;
    assert_eq!(panel.selected_id(), Some("wxid_fixture_peer"));
    panel.apply(Action::Select(0, "ilink:demo:peer".into()), &files)?;
    assert_eq!(panel.selected_id(), Some("ilink:demo:peer"));
    panel.apply(Action::Search("wxid_fixture_peer".into()), &files)?;
    assert_eq!(panel.selected_id(), Some("wxid_fixture_peer"));
    panel.apply(Action::Select(0, "ilink:demo:peer".into()), &files)?;
    assert_eq!(panel.selected_id(), Some("ilink:demo:peer"));
    panel.apply(Action::Select(0, "ilink:other:peer".into()), &files)?;
    assert_eq!(panel.selected_id(), Some("ilink:demo:peer"));
    panel.apply(Action::Search("no matches".into()), &files)?;
    assert!(panel.selected_id().is_none());
    panel.apply(Action::Search("".into()), &files)?;
    assert_eq!(panel.selected_id(), Some("wxid_fixture_peer"));
    Ok(())
}

#[test]
fn redirect_never_moves_a_source_to_another_person() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    panel.apply(Action::Select(0, "wxid_fixture_peer".into()), &files)?;
    panel
        .settings
        .as_mut()
        .unwrap()
        .config
        .channel_mut("wxid_fixture_peer")
        .unwrap()
        .merge_into = "ilink:other:peer".into();
    assert!(panel.apply(Action::Save, &files).is_err());
    assert_eq!(panel.selected_id(), Some("wxid_fixture_peer"));
    Ok(())
}

fn editable_panel() -> Result<(tempfile::TempDir, Files, Panel)> {
    let (dir, mut files, mut panel) = preview()?;
    let path = dir.path().join("bridge.yaml");
    fs::copy(&files.config, &path)?;
    files.config = path;
    panel.reload(&files)?;
    let exe = env::current_exe()?;
    fs::write(
        dir.path().join("runtime.json"),
        serde_json::to_vec(&serde_json::json!({"cli":exe, "python":exe, "listener":exe}))?,
    )?;
    panel.runtime = Some(Runtime::load(dir.path())?);
    Ok((dir, files, panel))
}

#[test]
fn merge_and_notifications_save_independently_of_chat_and_binding() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    let wx = "wxid_fixture_peer";
    let link = "ilink:demo:peer";
    for enabled in [false, true] {
        panel.apply(Action::Select(0, wx.into()), &files)?;
        panel.apply(
            Action::Change(Field::Merge(wx.into(), enabled), String::new()),
            &files,
        )?;
        panel.apply(Action::Save, &files)?;
        panel.apply(Action::Select(0, link.into()), &files)?;
        panel.apply(
            Action::Change(Field::Notifications(link.into(), enabled), String::new()),
            &files,
        )?;
        panel.apply(Action::Save, &files)?;
        let cfg = panel.config.as_ref().unwrap();
        let (contact, personal) = cfg.channel(wx).unwrap();
        let (_, ilink) = cfg.channel(link).unwrap();
        assert_eq!(personal.merges_materials(contact), enabled);
        assert_eq!(personal.merge_into, link);
        assert!(!personal.session.enabled && !personal.allows_notifications());
        assert!(ilink.session.enabled);
        assert_eq!(ilink.allows_notifications(), enabled);
        assert_eq!(panel.contact().channels.len(), 2);
    }
    Ok(())
}

#[test]
fn enrolled_channels_cannot_be_replaced() -> Result<()> {
    let (_dir, files, mut p) = editable_panel()?;
    for id in ["ilink:demo:peer", "wxid_fixture_peer"] {
        p.apply(Action::Select(0, id.into()), &files)?;
        assert!(p.stage_channel(id.into()).is_err());
        assert!(p.stage_channel("wxid_replacement".into()).is_err());
        assert!(!p.config_dirty());
    }
    Ok(())
}

#[test]
fn pending_channels_survive_reload_but_never_become_live_sources_without_an_id() -> Result<()> {
    use enroll::Event;
    let (_dir, files, mut p) = editable_panel()?;
    let count = p.config.as_ref().unwrap().all_channels().count();
    p.apply(Action::Link(Event::Add(Platform::WeChat)), &files)?;
    let slot = p.pending().unwrap();
    assert!(slot.edit.id.is_empty() && !slot.edit.session.enabled);
    assert_eq!(slot.edit.merge_into, "ilink:demo:peer");
    assert!(slot.edit.reply_to.is_empty() && !p.enrollment.active());
    p.apply(Action::Link(Event::Add(Platform::ILink)), &files)?;
    assert!(p.pending().unwrap().edit.session.enabled);
    assert!(!p.enrollment.scanning());
    p.apply(
        Action::Change(
            Field::BaseInstructions(String::new()),
            "<bridge.protocol>\n\n<role.general>".into(),
        ),
        &files,
    )?;
    p.apply(Action::Link(Event::Pending(0)), &files)?;
    assert_eq!(p.pending().unwrap().platform, Platform::WeChat);
    p.apply(Action::Save, &files)?;
    p.apply(Action::Reload, &files)?;
    assert_eq!(p.config.as_ref().unwrap().all_channels().count(), count);
    assert_eq!(p.pending_for_contact().count(), 2);
    p.apply(Action::Select(0, "ilink:other:peer".into()), &files)?;
    assert_eq!(p.pending_for_contact().count(), 0);
    p.apply(Action::Link(Event::Pending(0)), &files)?;
    assert!(p.pending().is_none());
    p.apply(Action::Select(0, "ilink:demo:peer".into()), &files)?;
    p.apply(Action::Link(Event::Pending(1)), &files)?;
    p.stage_channel("ilink:second:peer".into())?;
    p.apply(Action::Save, &files)?;
    let cfg = p.config.as_ref().unwrap();
    assert_eq!(cfg.all_channels().count(), count + 1);
    assert_eq!(
        cfg.channel("ilink:second:peer")
            .unwrap()
            .1
            .session
            .base_instructions,
        "<bridge.protocol>\n\n<role.general>"
    );
    assert_eq!(p.pending_for_contact().count(), 1);
    p.apply(Action::Link(Event::Pending(0)), &files)?;
    p.apply(Action::Link(Event::Delete), &files)?;
    p.apply(Action::Save, &files)?;
    assert_eq!(p.pending_for_contact().count(), 0);
    assert_eq!(p.config.as_ref().unwrap().all_channels().count(), count + 1);
    Ok(())
}

#[test]
fn add_a_channel_and_route_only_within_the_selected_person() -> Result<()> {
    use enroll::Event;
    let (_dir, files, mut p) = editable_panel()?;
    let second = "ilink:second:peer";
    let wx = "wxid_fixture_peer";
    p.apply(Action::Link(Event::Add(Platform::ILink)), &files)?;
    assert_eq!(p.pending().unwrap().platform, Platform::ILink);
    p.apply(Action::Link(Event::Delete), &files)?;
    assert!(!p.enrollment.active() && !p.config_dirty());
    p.apply(Action::Link(Event::Add(Platform::ILink)), &files)?;
    p.stage_channel(second.into())?;
    p.apply(Action::Save, &files)?;
    assert_eq!(p.selected_id(), Some(second));
    assert!(
        p.config
            .as_ref()
            .unwrap()
            .channel(second)
            .unwrap()
            .1
            .session
            .enabled
    );
    p.apply(Action::Link(Event::Select(wx.into())), &files)?;
    assert_eq!(
        p.contact()
            .material_targets()
            .into_iter()
            .map(|v| v.0)
            .collect::<Vec<_>>(),
        ["ilink:demo:peer", second]
    );
    p.apply(
        Action::Change(Field::MaterialsTo(wx.into()), second.into()),
        &files,
    )?;
    p.apply(Action::Save, &files)?;
    assert_eq!(
        p.config.as_ref().unwrap().channel(wx).unwrap().1.merge_into,
        second
    );
    p.apply(Action::Select(0, second.into()), &files)?;
    let before = fs::read(&files.config)?;
    p.apply(Action::Link(Event::Delete), &files)?;
    assert!(p.apply(Action::Save, &files).is_err());
    assert_eq!(before, fs::read(&files.config)?);
    p.apply(Action::Revert, &files)?;
    assert!(!p.config_dirty());
    Ok(())
}

#[test]
fn reply_selection_excludes_self_read_only_channels_and_other_contacts() -> Result<()> {
    let (_dir, files, mut p) = editable_panel()?;
    let first = "ilink:demo:peer";
    let second = "ilink:extra:peer";
    p.apply(Action::Select(0, first.into()), &files)?;
    assert!(
        p.contact()
            .reply_candidates(first)
            .is_empty()
    );
    p.apply(Action::Link(enroll::Event::Add(Platform::ILink)), &files)?;
    p.stage_channel(second.into())?;
    p.apply(Action::Save, &files)?;
    let choices = p
        .contact()
        .reply_candidates(second);
    assert_eq!(choices.len(), 1);
    assert_eq!(choices[0].0, first);
    for target in [first, ""] {
        p.change(Field::Reply(second.into()), target.into());
        p.apply(Action::Save, &files)?;
        let cfg = p.config.as_ref().unwrap();
        let ch = cfg.channel(second).unwrap().1;
        assert_eq!(ch.reply_to, target);
        assert_eq!(cfg.channel("wxid_fixture_peer").unwrap().1.merge_into, first);
    }
    Ok(())
}

#[test]
fn chat_channels_save_the_codex_switch_without_changing_delivery() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    for id in [
        "ilink:demo:peer",
        "wxid_fixture_peer",
        "wecom:operator",
        "wecom:group:ops",
        "10001@chatroom",
    ] {
        panel.apply(Action::Select(0, id.into()), &files)?;
        let before = panel.config.as_ref().unwrap().channel(id).unwrap().1.clone();
        panel.apply(
            Action::Change(
                Field::BindCodex(id.into(), !before.session.enabled),
                String::new(),
            ),
            &files,
        )?;
        panel.apply(Action::Save, &files)?;
        let saved = panel.config.as_ref().unwrap().channel(id).unwrap().1;
        assert_ne!(saved.session.enabled, before.session.enabled, "{id}");
        assert_eq!(saved.reply_to, before.reply_to);
        assert_eq!(saved.merge_into, before.merge_into);
    }
    Ok(())
}

#[test]
fn deleting_wechat_is_the_only_removal_step_and_preserves_ilink() -> Result<()> {
    use enroll::Event;
    let (_dir, files, mut p) = editable_panel()?;
    let wx = "wxid_fixture_peer";
    let id = "ilink:demo:peer";
    p.apply(Action::Select(0, wx.into()), &files)?;
    assert!(!p.config.as_ref().unwrap().channel(wx).unwrap().1.session.enabled);
    p.apply(
        Action::Change(Field::BindCodex(wx.into(), true), String::new()),
        &files,
    )?;
    p.apply(Action::Save, &files)?;
    assert!(p.config.as_ref().unwrap().channel(wx).unwrap().1.session.enabled);
    p.apply(Action::Link(Event::Delete), &files)?;
    p.apply(Action::Save, &files)?;
    assert!(p.config.as_ref().unwrap().channel(wx).is_none());
    assert_eq!(p.selected_id(), Some(id));
    assert_eq!(p.contact().channels.len(), 1);
    p.apply(Action::Link(Event::Add(Platform::WeChat)), &files)?;
    p.stage_channel(wx.into())?;
    p.apply(Action::Save, &files)?;
    let added = p.config.as_ref().unwrap().channel(wx).unwrap().1;
    assert_eq!(added.merge_into, id);
    assert!(!added.session.enabled);
    assert_eq!(p.selected_id(), Some(wx));
    assert_eq!(p.contact().channels.len(), 2);
    Ok(())
}

#[test]
fn name_editor_saves_one_person_across_bound_chats() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    let wx = "wxid_fixture_peer";
    panel.apply(Action::Select(0, wx.into()), &files)?;
    let contact_id = panel.contact().id.clone();
    panel.apply(Action::EditName, &files)?;
    panel.apply(
        Action::Change(Field::Label(contact_id), "新姓名".into()),
        &files,
    )?;
    panel.apply(Action::EditName, &files)?;
    assert!(panel.config_dirty());
    panel.apply(Action::Save, &files)?;
    let cfg = panel.config.as_ref().unwrap();
    assert_eq!(cfg.channel(wx).unwrap().0.name, "新姓名");
    assert_eq!(cfg.channel("ilink:demo:peer").unwrap().0.name, "新姓名");
    assert_eq!(cfg.channel("ilink:other:peer").unwrap().0.name, "乙");
    assert_eq!(panel.contact().name, "新姓名");
    assert!(!panel.editing_name);
    Ok(())
}

#[test]
fn source_preview_matches_saved_instructions_and_direct_role_references() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    let id = "ilink:demo:peer";
    panel.apply(Action::Select(0, id.into()), &files)?;
    let text = "先核对材料。\n<bridge.protocol>\n\n<session.info>\n\n<role.group>\n只报告差异。";
    panel.apply(
        Action::Change(Field::BaseInstructions(id.into()), text.into()),
        &files,
    )?;
    let preview = panel.prompt_preview()?;
    assert!(preview.starts_with("先核对材料。\n"));
    assert!(preview.ends_with("\n只报告差异。"));
    assert!(preview.contains("群聊普通消息只作背景"));
    assert!(!preview.contains("<role.group>"));
    panel.apply(Action::Save, &files)?;
    assert_eq!(panel.prompt_preview()?, preview);
    panel.apply(Action::Select(0, "wxid_fixture_peer".into()), &files)?;
    assert_eq!(panel.prompt_preview()?, preview);
    panel.apply(Action::Select(0, id.into()), &files)?;
    assert_eq!(
        panel
            .settings
            .as_ref()
            .unwrap()
            .config
            .channel(id)
            .unwrap()
            .1
            .session
            .base_instructions,
        text
    );
    let replacement = "仅在这个来源生效。\n";
    panel.apply(
        Action::Change(Field::BaseInstructions(id.into()), replacement.into()),
        &files,
    )?;
    assert_eq!(panel.prompt_preview()?, replacement);
    panel.apply(Action::Save, &files)?;
    assert_eq!(panel.prompt_preview()?, replacement);
    panel.apply(
        Action::InsertBaseVar(id.into(), "<role.private>".into()),
        &files,
    )?;
    assert!(panel.prompt_preview()?.contains("只处理明确的请求"));
    Ok(())
}

#[test]
fn nested_navigation_keeps_drafts_and_cross_group_search() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    panel.apply(Action::Page(1), &files)?;
    panel.apply(Action::Search("bridge.actions".into()), &files)?;
    assert_eq!(panel.page, 2);
    assert_eq!(panel.selected_id(), Some("protocol"));
    panel.apply(Action::Edit("protocol".into(), "草稿".into()), &files)?;
    panel.apply(Action::Page(3), &files)?;
    assert_eq!(panel.page, 2);
    assert_eq!(panel.draft.as_deref(), Some("草稿"));
    panel.apply(Action::Revert, &files)?;
    panel.apply(Action::Page(3), &files)?;
    assert_eq!(panel.page, 3);
    assert!(panel.search.is_empty());
    assert_eq!(panel.selected_id(), Some("command_help"));
    Ok(())
}

#[test]
fn model_page_edits_backend_model_and_default_tier() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    panel.apply(Action::Page(MODEL), &files)?;
    panel.apply(Action::Change(Field::Backend, "opencode".into()), &files)?;
    panel.apply(Action::Change(Field::Model, "gpt-6.3-astra".into()), &files)?;
    panel.apply(Action::Change(Field::DefaultTier, "medium".into()), &files)?;
    panel.apply(
        Action::Change(Field::TierModel("flash".into()), "gpt-6-luna".into()),
        &files,
    )?;
    panel.apply(
        Action::Change(Field::TierEffort("flash".into()), "low".into()),
        &files,
    )?;
    panel.apply(
        Action::Change(Field::TierModel("medium".into()), String::new()),
        &files,
    )?;
    panel.apply(
        Action::Change(Field::TierEffort("medium".into()), "medium".into()),
        &files,
    )?;
    panel.apply(
        Action::Change(Field::TierModel("ultra".into()), "gpt-6.3-astra".into()),
        &files,
    )?;
    panel.apply(
        Action::Change(Field::TierEffort("ultra".into()), "ultra".into()),
        &files,
    )?;
    assert!(panel.config_dirty());
    panel.apply(Action::Save, &files)?;
    let cfg = panel.config.as_ref().unwrap();
    assert_eq!(cfg.backend, "opencode");
    assert_eq!(cfg.model, "gpt-6.3-astra");
    assert_eq!(cfg.default_tier, "medium");
    assert_eq!(cfg.resolve_model(Some("flash")), ("gpt-6-luna", "low"));
    assert_eq!(
        cfg.resolve_model(Some("medium")),
        ("gpt-6.3-astra", "medium")
    );
    assert_eq!(cfg.resolve_model(Some("ultra")), ("gpt-6.3-astra", "ultra"));
    assert_eq!(cfg.resolve_model(None), ("gpt-6.3-astra", "medium"));
    Ok(())
}

#[test]
fn add_buttons_create_and_save_contact_group_virtual_channel_and_custom_role() -> Result<()> {
    let (_dir, files, mut p) = editable_panel()?;

    // 1. Add a new person contact from the Contacts search bar row and verify direct enrollment is allowed before saving.
    let before_contacts = p.settings.as_ref().unwrap().config.contacts.len();
    p.apply(Action::AddContact(ContactKind::Person), &files)?;
    assert_eq!(
        p.settings.as_ref().unwrap().config.contacts.len(),
        before_contacts + 1
    );
    assert!(p.pending().is_some());
    assert!(p.enrolling_new_contact());
    assert!(p.visible_channels().contains(&p.selected));
    p.apply(Action::Save, &files)?;
    assert_eq!(p.config.as_ref().unwrap().contacts.len(), before_contacts + 1);

    // 2. Add a new group contact, verify WeChat group picker can open immediately (without pre-saving),
    // cancel it, then fill its @chatroom ID manually and save.
    p.apply(Action::AddContact(ContactKind::Group), &files)?;
    assert!(p.enrolling_new_contact());
    p.apply(Action::Link(enroll::Event::Wechat), &files)?;
    assert!(p.enrollment.active());
    p.apply(Action::Link(enroll::Event::Cancel), &files)?;
    assert!(!p.enrollment.active());
    p.change(Field::PendingGroupId, "99999@chatroom".into());
    p.apply(Action::Save, &files)?;
    assert!(p.config.as_ref().unwrap().channel("99999@chatroom").is_some());

    // 3. Add a custom virtual channel, rename + switch trigger + save, then delete.
    p.apply(Action::Page(VIRTUAL), &files)?;
    p.apply(Action::AddVirtualChannel, &files)?;
    let vc_id = p.selected.clone();
    assert!(vc_id.starts_with("virtual:custom-"));
    p.change(Field::VirtualName(vc_id.clone()), "周报汇总".into());
    p.change(Field::VirtualTriggerKind(vc_id.clone()), "daily".into());
    p.change(Field::VirtualDailyTime(vc_id.clone()), "18:00".into());
    p.apply(Action::Save, &files)?;
    let saved_vc = p.config.as_ref().unwrap().virtual_channel(&vc_id).unwrap();
    assert_eq!(saved_vc.name, "周报汇总");
    assert_eq!(
        saved_vc.trigger,
        TriggerConfig::Daily {
            time: "18:00".into()
        }
    );
    p.apply(Action::DeleteVirtualChannel(vc_id.clone()), &files)?;
    p.apply(Action::Save, &files)?;
    assert!(p.config.as_ref().unwrap().virtual_channel(&vc_id).is_none());

    // 4. Add a custom preset role, edit + save, verify base_instructions resolves it, then delete.
    p.apply(Action::Page(4), &files)?;
    p.apply(Action::AddRole, &files)?;
    let role_key = p.selected.clone();
    assert_eq!(role_key, "role.custom_1");
    p.apply(
        Action::Edit(role_key.clone(), "你是严格的代码评审助手。".into()),
        &files,
    )?;
    p.apply(Action::Save, &files)?;
    assert_eq!(
        p.config.as_ref().unwrap().roles.get(&role_key),
        Some("你是严格的代码评审助手。")
    );
    let mut cfg = p.config.clone().unwrap();
    cfg.channel_mut("ilink:demo:peer")
        .unwrap()
        .session
        .base_instructions = format!("<{role_key}>");
    let templates = bridge::templates::Templates::new(&cfg.templates)?;
    let built = bridge::prompt::build_base_instructions(&cfg, "ilink:demo:peer", &templates)?;
    assert_eq!(built, "你是严格的代码评审助手。");

    p.apply(Action::DeleteRole(role_key.clone()), &files)?;
    assert!(p.config.as_ref().unwrap().roles.get(&role_key).is_none());
    Ok(())
}

#[test]
fn group_sender_switch_uses_the_reported_state_and_can_revert() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    panel.apply(Action::Page(CHANNELS), &files)?;
    let initial = panel
        .settings
        .as_ref()
        .unwrap()
        .config
        .wechat
        .prefer_group_sender;
    let toggle = |enabled| Action::Change(Field::PreferSender(enabled), String::new());
    panel.apply(toggle(initial), &files)?;
    assert!(!panel.config_dirty());
    panel.apply(toggle(!initial), &files)?;
    panel.apply(toggle(!initial), &files)?;
    assert!(panel.config_dirty());
    panel.apply(Action::Revert, &files)?;
    assert_eq!(
        panel
            .settings
            .as_ref()
            .unwrap()
            .config
            .wechat
            .prefer_group_sender,
        initial
    );
    assert!(!panel.config_dirty());
    Ok(())
}

#[test]
fn model_and_role_saved_or_reverted_together() -> Result<()> {
    let (dir, mut files, mut panel) = preview()?;
    let path = dir.path().join("bridge.yaml");
    fs::copy(&files.config, &path)?;
    files.config = path;
    panel.reload(&files)?;
    panel.apply(Action::Page(4), &files)?;
    for op in [Action::Revert, Action::Save] {
        panel.settings.as_mut().unwrap().config.model = "test-model".into();
        panel.apply(Action::Edit("role.private".into(), "新角色".into()), &files)?;
        panel.apply(op, &files)?;
        assert!(!panel.config_dirty());
        assert!(panel.draft.is_none());
    }
    let loaded = Config::load_with_templates(&files.config, files.templates.as_deref())?;
    assert_eq!(loaded.model, "test-model");
    assert_eq!(loaded.roles.private, "新角色");
    Ok(())
}

#[test]
fn unsupported_editor_syntax_keeps_source_rows_and_runtime_templates() -> Result<()> {
    let (_dir, files, mut panel) = preview()?;
    let count = panel.visible_channels().len();
    fs::write(
        files.templates.as_ref().unwrap(),
        "usage_ilink: '一行\n\n  下一行'\n",
    )?;
    assert!(panel.reload(&files).is_err());
    assert!(panel.editor.is_none());
    assert_eq!(panel.visible_channels().len(), count);
    assert_eq!(panel.template_body("usage_ilink"), "一行\n下一行");
    Ok(())
}

#[test]
fn json_switch_is_shared_and_leaves_the_template_text_unchanged() -> Result<()> {
    let (_dir, files, mut panel) = preview()?;
    panel.apply(Action::Page(2), &files)?;
    panel.apply(Action::ToggleJson, &files)?;
    assert!(!panel.editor.as_ref().unwrap().omit_empty_json());
    let saved = fs::read_to_string(files.templates.as_ref().unwrap())?;
    let nl = if saved.contains("\r\n") { "\r\n" } else { "\n" };
    assert!(saved.starts_with(&defaults_yaml()));
    assert!(saved.ends_with(&format!("omit_empty_json: false{nl}")));
    panel.apply(Action::ToggleJson, &files)?;
    assert!(panel.editor.as_ref().unwrap().omit_empty_json());
    Ok(())
}

#[test]
fn search_then_edit_one_role_and_preview_the_bound_session() -> Result<()> {
    let (_dir, files, mut panel) = preview()?;
    let before = fs::read(&files.config)?;
    let total = panel.visible_channels().len();
    panel.apply(Action::Search("ilink:demo:peer".into()), &files)?;
    let n = panel.visible_channels().len();
    assert!(n >= 2 && n < total);
    panel.apply(Action::Page(4), &files)?;
    panel.apply(
        Action::Edit("role.private".into(), "核验图纸。\r\n处理变更。".into()),
        &files,
    )?;
    panel.apply(Action::Page(0), &files)?;
    assert_eq!(panel.page, 4);
    panel.apply(Action::Save, &files)?;
    assert_eq!(panel.draft, None);
    panel.apply(Action::Page(0), &files)?;
    for id in ["wxid_fixture_peer", "ilink:demo:peer"] {
        panel.apply(Action::Select(0, id.into()), &files)?;
        assert!(panel.prompt_preview()?.contains("核验图纸。\n处理变更。"));
    }
    assert_eq!(before, fs::read(&files.config)?);
    Ok(())
}

#[test]
fn bad_variable_keeps_draft_and_revert_preserves_file() -> Result<()> {
    let (_dir, files, mut panel) = preview()?;
    panel.apply(Action::Page(2), &files)?;
    panel.apply(Action::Search("单条格式".into()), &files)?;
    assert_eq!(panel.selected_id(), Some("group_message"));
    panel.apply(
        Action::Edit("group_message".into(), "<unknown.var>".into()),
        &files,
    )?;
    assert!(panel.apply(Action::Save, &files).is_err());
    assert_eq!(panel.draft.as_deref(), Some("<unknown.var>"));
    panel.apply(Action::Revert, &files)?;
    assert!(panel.draft.is_none());
    assert_eq!(fs::read_to_string(files.templates.unwrap())?, defaults_yaml());
    Ok(())
}

#[test]
fn bot_settings_edit_and_save_shared_bots() -> Result<()> {
    let (_dir, files, mut panel) = editable_panel()?;
    panel.apply(Action::Page(CHANNELS), &files)?;
    panel.apply(Action::Change(Field::WeChatAccount, "wxid_new_host".into()), &files)?;
    panel.apply(Action::Change(Field::WeChatQr, "qr/card.png".into()), &files)?;
    panel.apply(Action::Change(Field::WeComName, "企微新名".into()), &files)?;
    assert!(panel.config_dirty());
    panel.apply(Action::Save, &files)?;
    let cfg = panel.config.as_ref().unwrap();
    assert_eq!(cfg.wechat.account, "wxid_new_host");
    assert_eq!(cfg.wechat.qr_image, "qr/card.png");
    assert_eq!(cfg.wecom.name, "企微新名");
    Ok(())
}

#[test]
fn readonly_config_and_stale_control_events_cannot_change_other_rows() -> Result<()> {
    let (_dir, mut files, mut panel) = preview()?;
    panel.apply(Action::Page(1), &files)?;
    panel.apply(Action::Select(1, "cc_message".into()), &files)?;
    panel.apply(Action::Edit("usage_ilink".into(), "旧内容".into()), &files)?;
    assert!(panel.draft.is_none());
    files.templates = None;
    panel.apply(Action::Reload, &files)?;
    assert_eq!(panel.selected_id(), Some("cc_message"));
    panel.apply(Action::Edit("cc_message".into(), "修改".into()), &files)?;
    assert!(panel.draft.is_none());
    Ok(())
}

#[test]
fn inserting_message_split_places_it_on_its_own_line_and_previews_multiple_messages() -> Result<()> {
    let (_dir, files, mut panel) = preview()?;
    panel.apply(Action::Page(3), &files)?;
    panel.apply(Action::Select(3, "command_unknown".into()), &files)?;
    panel.apply(
        Action::InsertVar("command_unknown".into(), "<message.split>".into()),
        &files,
    )?;
    let draft = panel.draft.clone().unwrap();
    assert!(draft.ends_with("\n<message.split>\n"));
    let second = format!("{draft}第二条提示");
    panel.apply(Action::Edit("command_unknown".into(), second.into()), &files)?;
    let preview_text = panel.prompt_live_preview("command_unknown", panel.draft.as_deref().unwrap());
    assert!(preview_text.contains("【第 1 条消息】"));
    assert!(preview_text.contains("【第 2 条消息】\n第二条提示"));
    panel.apply(Action::Save, &files)?;
    assert!(panel.draft.is_none());
    Ok(())
}
