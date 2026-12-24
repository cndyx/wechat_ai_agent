//! In-memory state owned by the relay's event loop. The caller runs the returned
//! actions and supplies monotonic seconds for deadlines, not message timestamps.
use std::collections::{BTreeMap, VecDeque};

use serde::Serialize;

use crate::message::Message;

const REMINDER_SECONDS: u64 = 10;
const GROUP_IDLE_SECONDS: u64 = 180;

/// Inputs are detached when the instruction arrives, even if the model is busy.
/// Silent group reviews have no requester.
#[derive(Clone, Debug, Default, PartialEq, Eq, Serialize)]
pub struct Batch {
    pub request: Option<Message>,
    pub materials: Vec<Message>,
    pub group_messages: Vec<Message>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct Run {
    pub id: u64,
    pub source_id: String,
    pub requester: String,
    pub reply_to: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub enum Action {
    Start(Run, Batch),
    Steer(Run, Batch),
    Remind {
        source_id: String,
        count: usize,
    },
    /// Resolve the current group outlet and call review. Never invent a sender.
    Idle(String),
    Queued,
    None,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SteerResult {
    Accepted,
    /// The backend confirmed that the original turn has ended.
    Declined,
    /// Delivery is uncertain. Do not replay the input.
    Unknown,
}

#[derive(Default)]
struct Inbox {
    materials: Vec<(u64, Message)>,
    group_messages: Vec<Message>,
    reminder: Option<u64>,
    idle: Option<u64>,
}

struct Pending {
    reply_to: String,
    batch: Batch,
}

#[derive(Default, PartialEq, Eq)]
enum Phase {
    #[default]
    Open,
    Steering,
    WaitingForSteerReply,
    WaitingForCompletion,
}

#[derive(Default)]
struct Session {
    active_run: Option<Run>,
    waiting: VecDeque<Pending>,
    phase: Phase,
}

#[derive(Default)]
pub struct Sessions {
    // Personal WeChat messages can arrive before /bind. Resolve bindings at
    // submission time, preserving reception order across all bound sources.
    inboxes: BTreeMap<String, Inbox>,
    by_source: BTreeMap<String, Session>,
    arrival: u64,
    last_run: u64,
}

impl Sessions {
    pub fn stage_material(&mut self, message: Message, now: u64, remind: bool) {
        let inbox = self.inboxes.entry(message.source_id.clone()).or_default();
        if remind && message.attachment_count() > 0 {
            inbox.reminder = Some(now + REMINDER_SECONDS);
        }
        self.arrival += 1;
        inbox.materials.push((self.arrival, message));
    }

    pub fn stage_group_message(&mut self, message: Message, now: u64) {
        let inbox = self.inboxes.entry(message.source_id.clone()).or_default();
        inbox.group_messages.push(message);
        inbox.idle = Some(now + GROUP_IDLE_SECONDS);
    }

    pub fn pending_materials(&self, source_id: &str, material_sources: &[String]) -> Vec<&Message> {
        let mut items: Vec<_> = self
            .inboxes
            .iter()
            .filter(|(id, _)| id.as_str() == source_id || material_sources.contains(id))
            .flat_map(|(_, inbox)| &inbox.materials)
            .collect();
        items.sort_unstable_by_key(|(seq, _)| *seq);
        items.into_iter().map(|(_, message)| message).collect()
    }

    pub fn pending_group_messages(&self, source_id: &str) -> &[Message] {
        self.inboxes
            .get(source_id)
            .map_or(&[], |inbox| &inbox.group_messages)
    }

    pub(crate) fn due_groups(&self, now: u64) -> Vec<String> {
        self.inboxes
            .iter()
            .filter(|(_, inbox)| inbox.idle.is_some_and(|t| now >= t))
            .map(|(id, _)| id.clone())
            .collect()
    }

    pub(crate) fn pending_wechat(&mut self, id: &str, bound: &[String]) -> Vec<&mut Message> {
        let mut items = vec![];
        for (source, inbox) in &mut self.inboxes {
            if source == id {
                items.extend(&mut inbox.group_messages);
            }
            if bound.contains(source) {
                items.extend(inbox.materials.iter_mut().map(|(_, msg)| msg));
            }
        }
        items
    }

    pub fn active_run(&self, source_id: &str) -> Option<&Run> {
        self.by_source.get(source_id)?.active_run.as_ref()
    }

    pub fn receiving(&self, source_id: &str, run_id: u64) -> Option<&Run> {
        let session = self.by_source.get(source_id)?;
        session
            .active_run
            .as_ref()
            .filter(|r| r.id == run_id && session.phase != Phase::WaitingForSteerReply)
    }

    /// Drain received messages before ticking so fresh input cancels old timers.
    pub fn tick(&mut self, now: u64) -> Vec<Action> {
        let mut actions = Vec::new();
        for (source_id, inbox) in &mut self.inboxes {
            if inbox.reminder.is_some_and(|due| now >= due) {
                inbox.reminder = None;
                let count = inbox
                    .materials
                    .iter()
                    .map(|(_, m)| m.attachment_count())
                    .sum();
                actions.push(Action::Remind {
                    source_id: source_id.clone(),
                    count,
                });
            }
            if inbox.idle.is_some_and(|due| now >= due) {
                inbox.idle = None;
                actions.push(Action::Idle(source_id.clone()));
            }
        }
        actions
    }

    /// The caller already classified this message as an explicit instruction.
    /// Any items sent together with the instruction stay on the request itself.
    pub fn request(
        &mut self,
        request: Message,
        material_sources: &[String],
        reply_to: &str,
    ) -> Action {
        let source_id = request.source_id.clone();
        let mut inbox = self.inboxes.remove(&source_id).unwrap_or_default();
        for id in material_sources {
            if let Some(bound) = self.inboxes.remove(id) {
                inbox.materials.extend(bound.materials);
            }
        }
        inbox.materials.sort_unstable_by_key(|(seq, _)| *seq);
        let batch = Batch {
            request: Some(request),
            materials: inbox
                .materials
                .into_iter()
                .map(|(_, message)| message)
                .collect(),
            group_messages: inbox.group_messages,
        };
        self.submit(&source_id, reply_to, batch)
    }

    pub fn review(&mut self, source_id: &str, reply_to: &str) -> Action {
        if self.pending_group_messages(source_id).is_empty() {
            return Action::None;
        }
        let group_messages = self.inboxes.remove(source_id).unwrap().group_messages;
        self.submit(
            source_id,
            reply_to,
            Batch {
                group_messages,
                ..Batch::default()
            },
        )
    }

    /// A welcome uses the private session but never consumes previously staged files.
    pub fn welcome(&mut self, source_id: &str, reply_to: &str) -> Action {
        self.submit(source_id, reply_to, Batch::default())
    }

    fn submit(&mut self, source_id: &str, reply_to: &str, batch: Batch) -> Action {
        let session = self.by_source.entry(source_id.to_owned()).or_default();
        session.waiting.push_back(Pending {
            reply_to: reply_to.into(),
            batch,
        });
        match self.dispatch(source_id) {
            Action::None => Action::Queued,
            action => action,
        }
    }

    // Serialize steering as well as turns. A later command cannot overtake a
    // queued request from another group member or a pending steer acknowledgement.
    fn dispatch(&mut self, source_id: &str) -> Action {
        let session = self.by_source.get_mut(source_id).unwrap();
        let Some(next) = session.waiting.front() else {
            return Action::None;
        };
        let requester = next.batch.request.as_ref().map(|m| m.sender.id.as_str());
        if let Some(run) = &session.active_run {
            if session.phase != Phase::Open
                || run.requester.is_empty()
                || requester != Some(run.requester.as_str())
                || run.reply_to != next.reply_to
            {
                return Action::None;
            }
            session.phase = Phase::Steering;
            return Action::Steer(run.clone(), session.waiting.pop_front().unwrap().batch);
        }
        self.last_run += 1;
        let requester = requester.unwrap_or_default().to_owned();
        let Pending { reply_to, batch } = session.waiting.pop_front().unwrap();
        let run = Run {
            id: self.last_run,
            source_id: source_id.into(),
            requester,
            reply_to,
        };
        session.active_run = Some(run.clone());
        Action::Start(run, batch)
    }

    pub fn finish(&mut self, source_id: &str, run_id: u64) -> Action {
        if self
            .active_run(source_id)
            .is_none_or(|run| run.id != run_id)
        {
            return Action::None;
        }
        let session = self.by_source.get_mut(source_id).unwrap();
        if session.phase == Phase::Steering || session.phase == Phase::WaitingForSteerReply {
            // Completion can race with an outstanding steer. Its reply decides
            // whether the detached batch must be run separately.
            session.phase = Phase::WaitingForSteerReply;
            return Action::None;
        }
        session.active_run = None;
        session.phase = Phase::Open;
        self.dispatch(source_id)
    }

    pub fn steered(
        &mut self,
        source_id: &str,
        run_id: u64,
        batch: Batch,
        result: SteerResult,
    ) -> Action {
        let Some(session) = self.by_source.get_mut(source_id) else {
            return Action::None;
        };
        let Some(run) = &session.active_run else {
            return Action::None;
        };
        if run.id != run_id
            || !matches!(session.phase, Phase::Steering | Phase::WaitingForSteerReply)
        {
            return Action::None;
        }
        if result == SteerResult::Declined {
            session.waiting.push_front(Pending {
                reply_to: run.reply_to.clone(),
                batch,
            });
        }
        if session.phase == Phase::WaitingForSteerReply {
            session.active_run = None;
        } else if result == SteerResult::Declined {
            // The previous turn's final event can still be queued behind the RPC reply.
            session.phase = Phase::WaitingForCompletion;
            return Action::None;
        }
        session.phase = Phase::Open;
        self.dispatch(source_id)
    }

    /// /clear cancels unsent inputs but leaves the running turn intact.
    pub fn clear(&mut self, source_id: &str, material_sources: &[String]) {
        self.inboxes.remove(source_id);
        for id in material_sources {
            self.inboxes.remove(id);
        }
        if let Some(session) = self.by_source.get_mut(source_id) {
            session.waiting.clear();
        }
    }

    /// /new also detaches the active run so late events cannot restart it.
    /// The caller interrupts the returned run and archives its native session.
    pub fn reset(&mut self, source_id: &str, material_sources: &[String]) -> Option<Run> {
        self.clear(source_id, material_sources);
        self.by_source.remove(source_id)?.active_run
    }
}
