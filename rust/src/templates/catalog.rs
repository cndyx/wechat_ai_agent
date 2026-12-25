//! Single source of truth for built-in template metadata and default bodies.
use serde::Deserialize;
use std::{
    collections::{BTreeMap, HashMap},
    sync::LazyLock,
};

const RAW_CATALOG: &str = include_str!("defaults.yaml");
pub const MESSAGE_SPLIT: &str = "message.split";

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum TemplateGroup {
    Conversation,
    Prompt,
    Menu,
}

impl TemplateGroup {
    pub const ALL: [Self; 3] = [Self::Conversation, Self::Prompt, Self::Menu];

    pub fn label(self) -> &'static str {
        match self {
            Self::Conversation => "用户消息",
            Self::Prompt => "模型提示词",
            Self::Menu => "自助菜单",
        }
    }

    pub fn index(self) -> usize {
        match self {
            Self::Conversation => 0,
            Self::Prompt => 1,
            Self::Menu => 2,
        }
    }
}

#[derive(Clone, Debug, Deserialize)]
pub struct VarSpec {
    #[serde(skip)]
    pub name: String,
    pub label: String,
    pub desc: String,
}

#[derive(Clone, Debug, Deserialize)]
pub struct TemplateSpec {
    pub key: String,
    pub group: TemplateGroup,
    pub title: String,
    pub usage: String,
    pub body: String,
    #[serde(default)]
    pub required: Vec<String>,
    #[serde(default)]
    pub optional: Vec<String>,
    #[serde(default)]
    pub structured: bool,
}

impl TemplateSpec {
    pub fn supports_split(&self) -> bool {
        matches!(self.group, TemplateGroup::Conversation | TemplateGroup::Menu)
    }

    pub fn allows(&self, var: &str) -> bool {
        (var == MESSAGE_SPLIT && self.supports_split())
            || self.required.iter().any(|v| v == var)
            || self.optional.iter().any(|v| v == var)
    }

    pub fn all_vars(&self) -> impl Iterator<Item = &str> {
        self.required
            .iter()
            .chain(&self.optional)
            .map(String::as_str)
    }
}

#[derive(Deserialize)]
struct RawCatalog {
    vars: BTreeMap<String, VarSpec>,
    templates: Vec<TemplateSpec>,
}

pub struct Catalog {
    pub vars: BTreeMap<String, VarSpec>,
    pub templates: Vec<TemplateSpec>,
    by_key: HashMap<String, usize>,
}

static CATALOG: LazyLock<Catalog> = LazyLock::new(|| {
    let raw: RawCatalog = serde_yaml_ng::from_str(RAW_CATALOG).expect("内置模板元数据格式错误");
    let mut vars = raw.vars;
    for (name, spec) in &mut vars {
        spec.name = name.clone();
    }
    let mut by_key = HashMap::with_capacity(raw.templates.len());
    for (idx, spec) in raw.templates.iter().enumerate() {
        let prev = by_key.insert(spec.key.clone(), idx);
        assert!(prev.is_none(), "内置模板 key 重复: {}", spec.key);
    }
    Catalog {
        vars,
        templates: raw.templates,
        by_key,
    }
});

/// Helpful hint when an older 2.0 draft template file uses a renamed key.
pub fn renamed_key_hint(key: &str) -> Option<&'static str> {
    match key {
        "ilink_reply" => Some("private_reply"),
        "wecom_reply" => Some("group_reply"),
        "ilink_progress" => Some("private_progress"),
        "wecom_progress" => Some("group_progress"),
        _ => None,
    }
}

impl Catalog {
    pub fn global() -> &'static Self {
        &CATALOG
    }

    pub fn get(&self, key: &str) -> Option<&TemplateSpec> {
        self.by_key.get(key).map(|&idx| &self.templates[idx])
    }

    pub fn var(&self, name: &str) -> Option<&VarSpec> {
        self.vars.get(name)
    }

    /// Render the flat `key: |-` YAML suitable for user overrides and `bridge defaults`.
    pub fn export_flat_yaml(&self) -> String {
        let mut out = String::new();
        let mut current_group = None;
        for spec in &self.templates {
            if current_group != Some(spec.group) {
                if !out.is_empty() {
                    out.push('\n');
                }
                out.push_str("# [");
                out.push_str(spec.group.label());
                out.push_str("]\n");
                current_group = Some(spec.group);
            } else {
                out.push('\n');
            }
            out.push_str("# ");
            out.push_str(&spec.title);
            out.push('\n');
            out.push_str(&spec.key);
            out.push_str(": |-\n");
            for line in spec.body.split('\n') {
                if !line.is_empty() {
                    out.push_str("  ");
                    out.push_str(line);
                }
                out.push('\n');
            }
        }
        out
    }
}
