use bridge::{
    message::{Message, MessageItem, Quote},
    session::{Action, Batch, Run, Sessions, SteerResult},
};

const PRIVATE: &str = "ilink:a:peer";
const WX: &str = "wxid_peer";
const GROUP: &str = "123@chatroom";

fn text(source: &str, id: &str) -> Message {
    Message::text(id, source, "alice", id)
}

fn file(name: &str) -> MessageItem {
    MessageItem::File {
        display_name: name.into(),
        path: format!("cache/{name}"),
    }
}

fn image(source: &str, id: &str) -> Message {
    Message {
        items: vec![MessageItem::Image {
            path: format!("{id}.jpg"),
            quality: "原图".into(),
        }],
        ..text(source, id)
    }
}

fn start(action: Action) -> (Run, Batch) {
    let Action::Start(run, batch) = action else {
        panic!("expected start, got {action:?}")
    };
    (run, batch)
}

fn steer(action: Action) -> (Run, Batch) {
    let Action::Steer(run, batch) = action else {
        panic!("expected steer, got {action:?}")
    };
    (run, batch)
}

#[test]
fn private_reminder_counts_only_direct_files_and_fires_once_per_burst() {
    let mut sessions = Sessions::default();
    sessions.stage_material(image(WX, "transfer"), 0, false);
    for source in [PRIVATE, "wecom:peer"] {
        let mut first = image(source, "img");
        first.items.push(file("单据.pdf"));
        sessions.stage_material(first, 0, true);
        sessions.stage_material(image(source, "img2"), 8, true);
        let failed = Message {
            items: vec![MessageItem::Unavailable {
                kind: "图片".into(),
                reason: "读取失败".into(),
            }],
            quote: Some(Quote {
                content: "请核对".into(),
                ..Default::default()
            }),
            ..text(source, "no_download")
        };
        sessions.stage_material(failed, 17, true);
        assert!(sessions.tick(17).is_empty());
        assert_eq!(
            sessions.tick(18),
            [Action::Remind {
                source_id: source.into(),
                count: 3
            }]
        );
        assert!(sessions.tick(60).is_empty());
        sessions.stage_material(image(source, "img3"), 61, true);
        assert_eq!(
            sessions.tick(71),
            [Action::Remind {
                source_id: source.into(),
                count: 4
            }]
        );
        assert!(sessions.active_run(source).is_none());
    }
}

#[test]
fn material_order_is_reception_order_not_clock_or_binding_order() {
    let mut sessions = Sessions::default();
    // The personal WeChat text is material even though it looks like a command.
    let mut forwarded = text(WX, "请采购 20 个");
    forwarded.time = 500;
    let first = image(PRIVATE, "a");
    let second = image("wxid_other", "b");
    let extra = ["wxid_other".to_string(), WX.to_string()];
    sessions.stage_material(forwarded.clone(), 10, false);
    sessions.stage_material(first.clone(), 11, true);
    sessions.stage_material(second.clone(), 12, false);
    sessions.stage_material(text("wxid_unbound", "另外一条"), 13, false);
    assert_eq!(sessions.pending_materials(PRIVATE, &[]), [&first]);
    assert_eq!(
        sessions.pending_materials(PRIVATE, &extra),
        [&forwarded, &first, &second]
    );
    let mut request = text(PRIVATE, "核对型号");
    request.items.push(file("清单.pdf"));
    let (_, batch) = start(sessions.request(request.clone(), &extra, PRIVATE));
    assert_eq!(batch.request, Some(request));
    assert_eq!(batch.materials, [forwarded, first, second]);
    assert!(sessions.pending_materials(PRIVATE, &extra).is_empty());
    assert_eq!(sessions.pending_materials("wxid_unbound", &[]).len(), 1);
    assert!(sessions.tick(40).is_empty());
}

#[test]
fn same_peer_on_two_accounts_has_separate_waiting_and_active_state() {
    let other = "ilink:b:peer";
    let mut sessions = Sessions::default();
    sessions.stage_material(image(PRIVATE, "a"), 0, true);
    sessions.stage_material(image(other, "b"), 0, true);
    let (run, batch) = start(sessions.request(text(PRIVATE, "ok"), &[], PRIVATE));
    assert_eq!(batch.materials, [image(PRIVATE, "a")]);
    assert_eq!(
        sessions.tick(10),
        [Action::Remind {
            source_id: other.into(),
            count: 1
        }]
    );
    let (second, batch) = start(sessions.request(text(other, "ok"), &[], other));
    assert_eq!(batch.materials, [image(other, "b")]);
    assert_ne!(run.id, second.id);
    sessions.finish(other, run.id);
    assert_eq!(sessions.active_run(other), Some(&second));
}

#[test]
fn idle_review_has_no_requester_and_new_group_posts_restart_deadline() {
    let mut sessions = Sessions::default();
    let a = text(GROUP, "聊天");
    let b = image(GROUP, "细节图");
    sessions.stage_group_message(a.clone(), 100);
    sessions.stage_group_message(b.clone(), 279);
    assert_eq!(
        sessions.pending_group_messages(GROUP),
        [a.clone(), b.clone()]
    );
    assert!(sessions.tick(458).is_empty());
    assert_eq!(sessions.tick(459), [Action::Idle(GROUP.into())]);
    assert!(sessions.tick(460).is_empty());
    let (run, batch) = start(sessions.review(GROUP, "wecom:room"));
    assert!(run.requester.is_empty());
    assert!(batch.request.is_none());
    assert_eq!(batch.group_messages, [a, b]);
    assert_eq!(sessions.review(GROUP, "wecom:room"), Action::None);
    assert_eq!(
        sessions.request(text(GROUP, "核对"), &[], PRIVATE),
        Action::Queued
    );
    let (next, batch) = start(sessions.finish(GROUP, run.id));
    assert_eq!(next.reply_to, PRIVATE);
    assert!(batch.group_messages.is_empty());
}

#[test]
fn each_group_command_freezes_context_and_reply_destination_before_waiting() {
    let mut sessions = Sessions::default();
    sessions.stage_group_message(image(GROUP, "A"), 0);
    let (alice, first) = start(sessions.request(text(GROUP, "核对"), &[], PRIVATE));
    assert_eq!(first.group_messages, [image(GROUP, "A")]);
    sessions.stage_group_message(image(GROUP, "B"), 5);
    let mut bob = Message::text("b", GROUP, "bob", "核对 B");
    bob.items.push(file("B.pdf"));
    // A different group member has a separate request even with a shared outlet.
    assert_eq!(sessions.request(bob.clone(), &[], PRIVATE), Action::Queued);
    sessions.stage_group_message(image(GROUP, "C"), 6);
    assert_eq!(
        sessions.request(text(GROUP, "核对 C"), &[], PRIVATE),
        Action::Queued
    );
    assert!(sessions.tick(190).is_empty());
    let (next, b) = start(sessions.finish(GROUP, alice.id));
    assert_eq!(next.requester, "bob");
    assert_eq!(next.reply_to, PRIVATE);
    assert_eq!(b.request, Some(bob));
    assert_eq!(b.group_messages, [image(GROUP, "B")]);
    let (third, c) = start(sessions.finish(GROUP, next.id));
    assert_eq!(third.requester, "alice");
    assert_eq!(c.group_messages, [image(GROUP, "C")]);
    assert_eq!(
        sessions.request(text(GROUP, "换出口"), &[], "wecom:room"),
        Action::Queued
    );
    assert_eq!(
        start(sessions.finish(GROUP, third.id)).0.reply_to,
        "wecom:room"
    );
}

#[test]
fn voice_steer_contains_only_new_material_and_never_updates_the_first_input() {
    let mut sessions = Sessions::default();
    sessions.stage_material(image(WX, "A"), 0, false);
    let bound = [WX.to_string()];
    let (run, first) = start(sessions.request(text(PRIVATE, "核对"), &bound, PRIVATE));
    sessions.stage_material(image(PRIVATE, "B"), 1, true);
    sessions.stage_material(text(WX, "补交说明"), 2, false);
    let voice = Message {
        items: vec![MessageItem::Voice {
            transcript: "继续核对".into(),
        }],
        ..text(PRIVATE, "voice")
    };
    let (same, batch) = steer(sessions.request(voice.clone(), &bound, PRIVATE));
    assert_eq!(run, same);
    assert_eq!(batch.request, Some(voice));
    assert_eq!(first.materials, [image(WX, "A")]);
    assert_eq!(batch.materials, [image(PRIVATE, "B"), text(WX, "补交说明")]);
    assert!(sessions.tick(100).is_empty());
    assert_eq!(
        sessions.steered(PRIVATE, run.id, batch, SteerResult::Accepted),
        Action::None
    );
    assert_eq!(sessions.active_run(PRIVATE), Some(&run));
    assert_eq!(sessions.finish(PRIVATE, run.id), Action::None);
}

#[test]
fn steer_results_are_serial_and_unknown_is_not_replayed() {
    let mut sessions = Sessions::default();
    let (run, _) = start(sessions.request(text(PRIVATE, "采购"), &[], PRIVATE));
    let (_, a) = steer(sessions.request(text(PRIVATE, "加一个"), &[], PRIVATE));
    assert_eq!(
        sessions.request(text(PRIVATE, "改颜色"), &[], PRIVATE),
        Action::Queued
    );
    let (same, b) = steer(sessions.steered(PRIVATE, run.id, a, SteerResult::Accepted));
    assert_eq!(same.id, run.id);
    assert_eq!(b.request.as_ref().unwrap().body(), "改颜色");
    assert_eq!(
        sessions.steered(PRIVATE, run.id, b, SteerResult::Unknown),
        Action::None
    );
    assert_eq!(sessions.finish(PRIVATE, run.id), Action::None);
    assert!(sessions.active_run(PRIVATE).is_none());
}

#[test]
fn rejected_steer_reuses_exact_batch_even_when_completion_races_it() {
    for finish_first in [false, true] {
        let mut sessions = Sessions::default();
        let (run, _) = start(sessions.request(text(PRIVATE, "核对"), &[], PRIVATE));
        sessions.stage_material(image(PRIVATE, "B"), 1, true);
        let (_, batch) = steer(sessions.request(text(PRIVATE, "下一个"), &[], PRIVATE));
        sessions.stage_material(image(PRIVATE, "C"), 2, true);
        if finish_first {
            assert_eq!(sessions.finish(PRIVATE, run.id), Action::None);
        }
        let ack = sessions.steered(PRIVATE, run.id, batch.clone(), SteerResult::Declined);
        let (next, replay) = if finish_first {
            start(ack)
        } else {
            assert_eq!(ack, Action::None);
            start(sessions.finish(PRIVATE, run.id))
        };
        assert_ne!(next.id, run.id);
        assert_eq!(replay, batch);
        assert_eq!(sessions.finish(PRIVATE, run.id), Action::None);
        assert_eq!(sessions.active_run(PRIVATE), Some(&next));
        assert_eq!(
            sessions.pending_materials(PRIVATE, &[]),
            [&image(PRIVATE, "C")]
        );
        assert_eq!(sessions.finish(PRIVATE, next.id), Action::None);
    }
}

#[test]
fn clear_is_source_scoped_and_reset_discards_late_completions() {
    let mut sessions = Sessions::default();
    let bound = [WX.to_string()];
    sessions.stage_material(image(WX, "A"), 0, false);
    sessions.stage_material(image(PRIVATE, "B"), 1, true);
    sessions.clear(WX, &[]);
    let (old, batch) = start(sessions.request(text(PRIVATE, "继续"), &bound, PRIVATE));
    assert_eq!(batch.materials, [image(PRIVATE, "B")]);
    let (_, inflight) = steer(sessions.request(text(PRIVATE, "追加"), &bound, PRIVATE));
    assert_eq!(
        sessions.request(text(PRIVATE, "还有"), &bound, PRIVATE),
        Action::Queued
    );
    sessions.clear(PRIVATE, &bound);
    assert_eq!(sessions.active_run(PRIVATE), Some(&old));
    sessions.stage_material(image(WX, "C"), 2, false);
    sessions.stage_material(image(PRIVATE, "D"), 2, true);
    assert_eq!(sessions.reset(PRIVATE, &bound), Some(old.clone()));
    assert!(sessions.tick(60).is_empty());
    let (new, batch) = start(sessions.request(text(PRIVATE, "您好"), &bound, PRIVATE));
    assert!(batch.materials.is_empty());
    assert_eq!(
        sessions.steered(PRIVATE, old.id, inflight, SteerResult::Declined),
        Action::None
    );
    assert_eq!(sessions.finish(PRIVATE, old.id), Action::None);
    assert_eq!(sessions.active_run(PRIVATE), Some(&new));
}
