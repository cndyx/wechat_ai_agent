use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct Sender {
    pub id: String,
    pub name: String,
}

impl Sender {
    pub fn identity(&self) -> &str {
        if self.name.is_empty() {
            &self.id
        } else {
            &self.name
        }
    }
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct Quote {
    pub message_id: String,
    pub content: String,
    // Only a verified local record may supply the source of a copied reply.
    pub source_session_id: Option<String>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct ForwardLine {
    pub sender: String,
    pub time: String,
    pub content: ForwardContent,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ForwardContent {
    Text(String),
    Attachment { kind: String, display_name: String },
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum MessageItem {
    Text {
        text: String,
    },
    Voice {
        transcript: String,
    },
    File {
        display_name: String,
        path: String,
    },
    Image {
        path: String,
        #[serde(default)]
        quality: String,
    },
    Unavailable {
        kind: String,
        reason: String,
    },
    WechatFile {
        display_name: String,
        pending: bool,
    },
    Location {
        fields: Vec<(String, String)>,
    },
    Card {
        title: String,
        subtype: String,
        fields: Vec<(String, String)>,
    },
    ForwardRecord {
        title: String,
        lines: Vec<ForwardLine>,
    },
    Forwarded {
        content: String,
    },
}

#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(default)]
pub struct Message {
    pub id: String,
    pub source_id: String,
    pub sender: Sender,
    /// Unix timestamp, in seconds.
    pub time: u64,
    pub items: Vec<MessageItem>,
    pub quote: Option<Quote>,
}

impl Message {
    pub fn text(id: &str, source_id: &str, sender_id: &str, text: &str) -> Self {
        Self {
            id: id.into(),
            source_id: source_id.into(),
            sender: Sender {
                id: sender_id.into(),
                ..Default::default()
            },
            items: vec![MessageItem::Text { text: text.into() }],
            ..Self::default()
        }
    }

    fn instruction_parts(&self) -> impl Iterator<Item = &str> {
        self.items.iter().filter_map(|item| match item {
            MessageItem::Text { text } | MessageItem::Voice { transcript: text }
                if !text.trim().is_empty() =>
            {
                Some(text.as_str())
            }
            _ => None,
        })
    }

    pub fn has_instruction(&self) -> bool {
        self.instruction_parts().next().is_some()
    }

    pub fn body(&self) -> String {
        self.instruction_parts().collect::<Vec<_>>().join("\n")
    }

    pub fn attachment_count(&self) -> usize {
        self.items
            .iter()
            .filter(|item| matches!(item, MessageItem::File { .. } | MessageItem::Image { .. }))
            .count()
    }
}
