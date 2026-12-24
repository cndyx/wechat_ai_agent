use bridge::{
    config::Config,
    editor::Editor,
    templates::{DEFAULTS, Templates},
};
use std::fs;
use tempfile::tempdir;

#[test]
fn full_catalog_and_roles_round_trip_through_bridge() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("第五版.yaml");
    let original = format!(
        "{DEFAULTS}\n# 角色\nrole.private: 私聊\nrole.group: |-\n  群聊\nrole.general: '通用'\n"
    );
    fs::write(&path, &original).unwrap();
    let mut editor = Editor::load(&path).unwrap();
    let defaults = Templates::new(&Default::default()).unwrap();
    let catalog = defaults.catalog();
    assert_eq!(catalog.len(), 85);
    for (_, _, key, text) in catalog {
        assert_eq!(editor.body(key), Some(text), "{key}");
    }
    editor.validate("role.private", "<literal.text>").unwrap();
    assert_eq!(fs::read_to_string(&path).unwrap(), original);
    assert_eq!(editor.body("role.private"), Some("私聊"));
    editor.save("role.private", "<literal.text>").unwrap();
    editor.save("role.group", "群聊\r\n第二行").unwrap();
    editor.save("role.general", "").unwrap();
    editor.save("ilink_reply", "💬 <reply.content>").unwrap();

    let cfg =
        Config::load_with_templates("../tests/fixtures/v1.1/sample.yaml", Some(&path)).unwrap();
    assert_eq!(cfg.added_prompts.len(), 85);
    assert_eq!(cfg.private_instructions, "<literal.text>");
    assert_eq!(cfg.instructions, "群聊\n第二行");
    assert_eq!(cfg.general_instructions, "");
    assert_eq!(cfg.added_prompts["ilink_reply"], "💬 <reply.content>");
    Templates::from_config(&cfg).unwrap();
}

#[test]
fn preserve_bytes_around_changed_body_even_with_bom_and_crlf() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("测试.yaml");
    let before =
        "\u{feff}# 中文注释\r\nrole.group: '不改 # 💬'\r\n\r\n# 模板\r\nilink_reply: |-  # 保留";
    let after = "\r\n\r\n# 顺序不变\r\nrole.general: 原样保留";
    let raw = format!("{before}\r\n  旧\r\n\r\n  <reply.content>{after}");
    fs::write(&path, &raw).unwrap();
    let mut editor = Editor::load(&path).unwrap();
    editor
        .save("ilink_reply", "旧\r\n\r\n<reply.content>")
        .unwrap();
    assert_eq!(fs::read_to_string(&path).unwrap(), raw);
    editor
        .save("ilink_reply", "新\n\n# 正文\n<reply.content>")
        .unwrap();
    assert_eq!(
        fs::read_to_string(&path).unwrap(),
        format!("{before}\r\n  新\r\n\r\n  # 正文\r\n  <reply.content>{after}")
    );
}

#[test]
fn inline_comments_and_spaces_survive_repeated_edits() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("roles.yaml");
    fs::write(
        &path,
        "role.group: '示例 # 旧'  # 分组\nrole.private: 私聊 # 私人\n",
    )
    .unwrap();
    let mut editor = Editor::load(&path).unwrap();
    for text in [
        "  两个空格",
        "\n  开头缩进\n普通行",
        " ",
        "姓名: #\n\n",
        "",
        "最终内容",
    ] {
        editor.save("role.group", text).unwrap();
        assert_eq!(Editor::load(&path).unwrap().body("role.group"), Some(text));
    }
    editor.save("role.private", "新").unwrap();
    assert_eq!(
        fs::read_to_string(&path).unwrap(),
        "role.group: |-  # 分组\n  最终内容\nrole.private: |- # 私人\n  新\n"
    );
}

#[test]
fn indented_comments_outside_the_scalar_are_not_its_body() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("comments.yaml");
    let tail = "\n  # 保留注释\n\nrole.private: 测试\n";
    fs::write(
        &path,
        format!("role.general: |-\n    旧内容\n    # 正文{tail}"),
    )
    .unwrap();
    let mut editor = Editor::load(&path).unwrap();
    assert_eq!(editor.body("role.general"), Some("旧内容\n# 正文"));
    editor.save("role.general", "更新").unwrap();
    assert_eq!(
        fs::read_to_string(&path).unwrap(),
        format!("role.general: \"更新\"{tail}")
    );
}

#[test]
fn invalid_edits_keep_both_memory_and_file_unchanged() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("partial.yaml");
    let raw = "role.general: 通用";
    fs::write(&path, raw).unwrap();
    let mut editor = Editor::load(&path).unwrap();
    for (key, value, reason) in [
        ("unknown", "值", "未知模板"),
        ("file", "缺少路径", "file.path"),
        ("file", "<file.path> <file.unsupported>", "不支持"),
        ("ilink_reply", "<reply.content><reply.content>", "恰好"),
    ] {
        assert!(
            editor
                .validate(key, value)
                .unwrap_err()
                .to_string()
                .contains(reason)
        );
        assert!(editor.save(key, value).is_err());
        assert_eq!(editor.body(key), None);
        assert_eq!(fs::read_to_string(&path).unwrap(), raw);
    }
    editor.save("file", "<file.path>").unwrap();
    assert_eq!(
        fs::read_to_string(&path).unwrap(),
        "role.general: 通用\nfile: |-\n  <file.path>\n"
    );
}

#[test]
fn reject_unsupported_yaml_and_normal_service_configuration() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("unsupported.yaml");
    for text in [
        "sources:\n  - conversation: demo\n",
        "role.group: >-\n  folded\n",
        "role.private: first\nrole.private: second\n",
        "role.private: first\n  continued\n",
        "role.group: true\n",
        "role.general: !custom abc\n",
    ] {
        fs::write(&path, text).unwrap();
        assert!(Editor::load(&path).is_err(), "{text}");
        assert_eq!(fs::read_to_string(&path).unwrap(), text);
    }
}

#[test]
fn a_conflict_never_overwrites_external_edits_or_an_existing_temp_file() {
    let dir = tempdir().unwrap();
    let path = dir.path().join("test.yaml");
    let temp = dir.path().join("test.yaml.tmp");
    fs::write(&path, "role.group: 旧").unwrap();
    let mut editor = Editor::load(&path).unwrap();
    fs::write(&temp, "其他文件").unwrap();
    assert!(editor.save("role.group", "新").is_err());
    assert_eq!(fs::read_to_string(&temp).unwrap(), "其他文件");
    fs::remove_file(&temp).unwrap();

    let changed = "# 仅外部注释变了\nrole.group: 旧";
    fs::write(&path, changed).unwrap();
    for value in ["旧", "新"] {
        let err = editor.save("role.group", value).unwrap_err().to_string();
        assert!(err.contains("外部修改"), "{err}");
        assert_eq!(editor.body("role.group"), Some("旧"));
        assert_eq!(fs::read_to_string(&path).unwrap(), changed);
        assert!(!temp.exists());
    }
}
