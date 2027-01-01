use paradox_proto::{
    decode_delta_payload, encode_delta_payload, is_ril_prefix, parse_ril_command, parse_ril_plan,
    ClientHello, FrameDeltaMeta, FrameHeader, NodeMessage, ProtoError, ServerHello, DIR_C2S,
    DIR_S2C, DOMAIN_C2S, DOMAIN_KEYS, DOMAIN_S2C, FRAME_VERSION, HEADER_LEN, MAX_DELTA_META_LEN,
    MSG_DELTA, MSG_JSON, PROTO_VERSION,
};
use serde_json::json;

#[test]
fn protocol_constants_match_spec() {
    assert_eq!(PROTO_VERSION, "pnp/1");
    assert_eq!(FRAME_VERSION, 0x01);
    assert_eq!(DIR_C2S, 0x01);
    assert_eq!(DIR_S2C, 0x02);
    assert_eq!(MSG_JSON, 0x01);
    assert_eq!(MSG_DELTA, 0x02);
    assert_eq!(HEADER_LEN, 13);
    assert_eq!(MAX_DELTA_META_LEN, 64 * 1024);
    assert_eq!(DOMAIN_C2S, b"PARADOX-PNP-V1-C2S\0");
    assert_eq!(DOMAIN_S2C, b"PARADOX-PNP-V1-S2C\0");
    assert_eq!(DOMAIN_KEYS, b"PARADOX-PNP-V1-KEYS\0");
}

#[test]
fn frame_header_encode_decode_and_nonce_layout() {
    let header = FrameHeader {
        version: FRAME_VERSION,
        direction: DIR_C2S,
        msg_kind: MSG_DELTA,
        seq: 0x0102_0304_0506_0708,
        flags: 0xABCD,
    };
    let encoded = header.encode();
    assert_eq!(
        encoded,
        [
            0x01, 0x01, 0x02, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, 0xAB, 0xCD
        ]
    );
    assert_eq!(FrameHeader::decode(&encoded).unwrap(), header);
    assert_eq!(
        header.nonce(),
        [0x00, 0x00, 0x00, 0x01, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08]
    );

    let s2c = FrameHeader {
        version: FRAME_VERSION,
        direction: DIR_S2C,
        msg_kind: MSG_JSON,
        seq: 1,
        flags: 0,
    };
    assert_eq!(
        s2c.nonce(),
        [0, 0, 0, DIR_S2C, 0, 0, 0, 0, 0, 0, 0, 1]
    );
}

#[test]
fn frame_header_decode_rejects_invalid_inputs() {
    assert!(matches!(
        FrameHeader::decode(&[0x01; 12]),
        Err(ProtoError::TruncatedHeader {
            expected: 13,
            actual: 12
        })
    ));

    let mut bad_ver = [0u8; 13];
    bad_ver[0] = 0x02;
    bad_ver[1] = DIR_C2S;
    bad_ver[2] = MSG_JSON;
    assert!(matches!(
        FrameHeader::decode(&bad_ver),
        Err(ProtoError::InvalidVersion(0x02))
    ));

    let mut bad_dir = [0u8; 13];
    bad_dir[0] = FRAME_VERSION;
    bad_dir[1] = 0x09;
    bad_dir[2] = MSG_JSON;
    assert!(matches!(
        FrameHeader::decode(&bad_dir),
        Err(ProtoError::InvalidDirection(0x09))
    ));

    let mut bad_kind = [0u8; 13];
    bad_kind[0] = FRAME_VERSION;
    bad_kind[1] = DIR_S2C;
    bad_kind[2] = 0x04;
    assert!(matches!(
        FrameHeader::decode(&bad_kind),
        Err(ProtoError::InvalidMsgKind(0x04))
    ));
}

#[test]
fn delta_payload_roundtrip_and_limits() {
    let meta = FrameDeltaMeta {
        seq: 7,
        width: 1920,
        height: 1080,
        roi_box: Some([10, 20, 300, 400]),
        dhash: "0123456789abcdef".to_string(),
        change_ratio: 0.25,
        delta_t_ms: 16.5,
        full_frame: false,
    };
    let img = vec![0xFF, 0xD8, 0xFF, 0xE0, 0x01, 0x02, 0xFF, 0xD9];
    let payload = encode_delta_payload(&meta, &img).unwrap();
    let (decoded_meta, decoded_img) = decode_delta_payload(&payload).unwrap();
    assert_eq!(decoded_meta, meta);
    assert_eq!(decoded_img, img);

    let full_meta = FrameDeltaMeta {
        roi_box: None,
        full_frame: true,
        ..meta.clone()
    };
    let empty_payload = encode_delta_payload(&full_meta, &[]).unwrap();
    let (m2, i2) = decode_delta_payload(&empty_payload).unwrap();
    assert_eq!(m2, full_meta);
    assert!(i2.is_empty());

    // Integer meta_len JSON compatibility with Python vectors.
    let int_dt = br#"{"seq":1,"width":10,"height":10,"roi_box":null,"dhash":"aa","change_ratio":0.5,"delta_t_ms":42,"full_frame":true}"#;
    let mut raw = (int_dt.len() as u32).to_be_bytes().to_vec();
    raw.extend_from_slice(int_dt);
    let (m3, _) = decode_delta_payload(&raw).unwrap();
    assert_eq!(m3.delta_t_ms, 42.0);

    // Oversized meta_len rejected on decode.
    let oversized_len = ((MAX_DELTA_META_LEN + 1) as u32).to_be_bytes();
    assert!(matches!(
        decode_delta_payload(&oversized_len),
        Err(ProtoError::DeltaMetaTooLarge { .. })
    ));

    // Oversized meta_len rejected on encode.
    let huge_meta = FrameDeltaMeta {
        dhash: "a".repeat(MAX_DELTA_META_LEN + 16),
        ..meta
    };
    assert!(matches!(
        encode_delta_payload(&huge_meta, &[]),
        Err(ProtoError::DeltaMetaTooLarge { .. })
    ));

    // Truncated payloads rejected.
    assert!(matches!(
        decode_delta_payload(&[0, 0, 1]),
        Err(ProtoError::TruncatedDeltaPayload)
    ));
    assert!(matches!(
        decode_delta_payload(&[0, 0, 0, 10, b'{', b'}']),
        Err(ProtoError::TruncatedDeltaPayload)
    ));
}

#[test]
fn handshake_and_node_message_serde_roundtrip() {
    let ch = ClientHello {
        msg_type: "client_hello".to_string(),
        protocol: PROTO_VERSION.to_string(),
        device_id: "dev-1".to_string(),
        client_x25519_pub: "pub".to_string(),
        client_nonce: "nonce".to_string(),
        timestamp_ms: 1700000000000,
        client_sig: "sig".to_string(),
    };
    let ch_val = serde_json::to_value(&ch).unwrap();
    assert_eq!(ch_val["type"], "client_hello");
    assert!(ch_val.get("msg_type").is_none());
    assert_eq!(serde_json::from_value::<ClientHello>(ch_val).unwrap(), ch);

    let sh = ServerHello {
        msg_type: "server_hello".to_string(),
        protocol: PROTO_VERSION.to_string(),
        server_x25519_pub: "spub".to_string(),
        server_nonce: "snonce".to_string(),
        session_id: "sid-1".to_string(),
        server_sig: "ssig".to_string(),
    };
    let sh_val = serde_json::to_value(&sh).unwrap();
    assert_eq!(sh_val["type"], "server_hello");
    assert_eq!(serde_json::from_value::<ServerHello>(sh_val).unwrap(), sh);

    let messages = vec![
        NodeMessage::NodeRegister {
            device_name: "workstation".into(),
            os: "linux".into(),
            arch: "x86_64".into(),
            screen_width: 1920,
            screen_height: 1080,
            capabilities: vec!["screen".into(), "input".into()],
            version: "0.1.0".into(),
        },
        NodeMessage::NodeReady {
            session_id: "sid".into(),
            heartbeat_ms: 15000,
            safety_mode: "probe_v1".into(),
        },
        NodeMessage::RpcRequest {
            req_id: "r1".into(),
            action: "click".into(),
            args: json!({"x": 10, "y": 20}),
            requires_approval: true,
            risk_tier: "high".into(),
            reason: "button".into(),
            deadline_ms: 5000,
        },
        NodeMessage::RpcResponse {
            req_id: "r1".into(),
            ok: false,
            data: json!({}),
            error: Some("denied".into()),
            latency_ms: 12.5,
            denied_by_user: true,
        },
        NodeMessage::BargeIn {
            reason: "esc2".into(),
            timestamp_ms: 123,
        },
        NodeMessage::Ping { timestamp_ms: 1 },
        NodeMessage::Pong { timestamp_ms: 2 },
        NodeMessage::Error {
            code: "E_FAIL".into(),
            message: "boom".into(),
        },
    ];
    let expected_tags = [
        "node_register",
        "node_ready",
        "rpc_request",
        "rpc_response",
        "barge_in",
        "ping",
        "pong",
        "error",
    ];
    for (msg, tag) in messages.into_iter().zip(expected_tags) {
        let v = serde_json::to_value(&msg).unwrap();
        assert_eq!(v["type"], tag);
        let back: NodeMessage = serde_json::from_value(v).unwrap();
        assert_eq!(back, msg);
    }

    // Verify optional defaults on rpc_request & rpc_response.
    let req: NodeMessage = serde_json::from_value(json!({
        "type": "rpc_request",
        "req_id": "r2",
        "action": "shot",
        "args": {}
    }))
    .unwrap();
    assert!(matches!(
        req,
        NodeMessage::RpcRequest {
            requires_approval: false,
            deadline_ms: 0,
            ..
        }
    ));

    let resp: NodeMessage = serde_json::from_value(json!({
        "type": "rpc_response",
        "req_id": "r2",
        "ok": true
    }))
    .unwrap();
    assert!(matches!(
        resp,
        NodeMessage::RpcResponse {
            denied_by_user: false,
            error: None,
            ..
        }
    ));
}

#[test]
fn ril_parser_parity_all_verbs() {
    let s = parse_ril_command("click 512,340").unwrap();
    assert_eq!(s.tool, "CLICK_SCREEN");
    assert_eq!(s.args, json!({"x": 512, "y": 340, "button": "left"}));
    assert_eq!(s.reason, "RIL click");

    let s = parse_ril_command("CLICK middle -10,20").unwrap();
    assert_eq!(s.args, json!({"x": -10, "y": 20, "button": "middle"}));

    let s = parse_ril_command("click -10, 20").unwrap();
    assert_eq!(s.args, json!({"x": -10, "y": 20, "button": "left"}));

    // Matches Python ril.py split() parity (3 tokens does not match button+coord rule).
    assert!(parse_ril_command("CLICK middle -10, 20").is_none());

    let s = parse_ril_command("rclick 10,20").unwrap();
    assert_eq!(s.args, json!({"x": 10, "y": 20, "button": "right"}));

    let s = parse_ril_command("dclick 10,20").unwrap();
    assert_eq!(
        s.args,
        json!({"x": 10, "y": 20, "button": "left", "double": true})
    );

    let s = parse_ril_command("doubleclick right 5,6").unwrap();
    assert_eq!(
        s.args,
        json!({"x": 5, "y": 6, "button": "right", "double": true})
    );

    let s = parse_ril_command(r#"type "hello \"world\"""#).unwrap();
    assert_eq!(s.tool, "TYPE_TEXT");
    assert_eq!(s.args, json!({"text": r#"hello "world""#}));

    let s = parse_ril_command("type! 'search query'").unwrap();
    assert_eq!(s.tool, "TYPE_TEXT");
    assert_eq!(s.args, json!({"text": "search query", "press_enter": true}));

    assert!(parse_ril_command(r#"type """#).is_none());
    assert!(parse_ril_command("type").is_none());

    let s = parse_ril_command("key ctrl+l").unwrap();
    assert_eq!(s.tool, "PRESS_KEY");
    assert_eq!(s.args, json!({"key": "ctrl+l"}));

    let s = parse_ril_command("scroll up 99").unwrap();
    assert_eq!(s.tool, "SCROLL");
    assert_eq!(s.args, json!({"direction": "up", "clicks": 20}));

    let s = parse_ril_command("scroll 0").unwrap();
    assert_eq!(s.args, json!({"direction": "down", "clicks": 1}));

    let s = parse_ril_command("open 'Google Chrome'").unwrap();
    assert_eq!(s.tool, "OPEN_APP");
    assert_eq!(s.args, json!({"app_name": "Google Chrome"}));

    let s = parse_ril_command("url https://example.com").unwrap();
    assert_eq!(s.tool, "OPEN_URL");
    assert_eq!(s.args, json!({"url": "https://example.com"}));
    assert!(parse_ril_command("url ftp://example.com").is_none());
    assert!(parse_ril_command("url javascript:alert(1)").is_none());

    let s = parse_ril_command("shot").unwrap();
    assert_eq!(s.tool, "SCREENSHOT");
    assert_eq!(s.args, json!({}));

    let s = parse_ril_command("wait").unwrap();
    assert_eq!(s.tool, "WAIT_SETTLE");
    assert_eq!(s.args, json!({"ms": 250}));

    assert_eq!(parse_ril_command("wait 10").unwrap().args, json!({"ms": 50}));
    assert_eq!(
        parse_ril_command("wait 99999").unwrap().args,
        json!({"ms": 5000})
    );
    assert_eq!(
        parse_ril_command("wait abc").unwrap().args,
        json!({"ms": 250})
    );

    assert!(parse_ril_command("").is_none());
    assert!(parse_ril_command("unknown 123").is_none());
    assert!(parse_ril_command("click bad").is_none());
    assert!(parse_ril_command("open").is_none());

    assert!(is_ril_prefix("  «click 1,2»"));
    assert!(!is_ril_prefix("hello «click 1,2»"));

    let plan = parse_ril_plan("noise «bad «click 10,20» middle «type! \"hi\"» «unknown»").unwrap();
    assert_eq!(plan.format, "ril");
    assert_eq!(plan.goal, "Execute CLICK_SCREEN");
    assert_eq!(plan.steps.len(), 2);

    let many = "«shot»".repeat(15);
    let capped = parse_ril_plan(&many).unwrap();
    assert_eq!(capped.steps.len(), 12);

    assert!(parse_ril_plan("no commands here").is_none());
    assert!(parse_ril_plan("«only_unknown»").is_none());
}

#[test]
fn audio_payload_and_overlay_voice_messages_roundtrip() {
    use paradox_proto::{
        decode_audio_payload, encode_audio_payload, VoiceAudioMeta, DIR_C2S, FRAME_VERSION,
        MSG_AUDIO,
    };

    let hdr = FrameHeader {
        version: FRAME_VERSION,
        direction: DIR_C2S,
        msg_kind: MSG_AUDIO,
        seq: 7,
        flags: 0,
    };
    let enc = hdr.encode();
    assert_eq!(FrameHeader::decode(&enc).unwrap(), hdr);

    let meta = VoiceAudioMeta {
        format: "wav".into(),
        sample_rate: 16_000,
        channels: 1,
        lang: "en-IN".into(),
        mode: "ptt".into(),
        text: "hello".into(),
    };
    let audio = b"RIFF....WAVEfmt ".to_vec();
    let payload = encode_audio_payload(&meta, &audio).unwrap();
    let (dec_meta, dec_audio) = decode_audio_payload(&payload).unwrap();
    assert_eq!(dec_meta, meta);
    assert_eq!(dec_audio, audio);

    let msgs = vec![
        NodeMessage::OverlayCursor {
            x: 120,
            y: 340,
            label: "clicking Rectangle".into(),
            action: "click".into(),
            duration_ms: 900,
        },
        NodeMessage::OverlayTrail {
            points: vec![[10, 20], [50, 80]],
            label: "drawing".into(),
        },
        NodeMessage::WindowVisibility {
            visible: false,
            reason: "screenshot".into(),
        },
        NodeMessage::VoiceTranscript {
            text: "open paint".into(),
            language: "english".into(),
            stopped: false,
        },
        NodeMessage::ChatReply {
            text: "Opened Paint.".into(),
            language: "english".into(),
        },
    ];
    for m in msgs {
        let j = serde_json::to_string(&m).unwrap();
        let back: NodeMessage = serde_json::from_str(&j).unwrap();
        assert_eq!(back, m);
    }
}

#[test]
fn ril_parses_extended_cursor_verbs_and_parens() {
    let cid = parse_ril_command("click_id [9]").unwrap();
    assert_eq!(cid.tool, "CLICK_ID");
    assert_eq!(cid.args["id"], 9);

    let dcid = parse_ril_command("dclick_id 12").unwrap();
    assert_eq!(dcid.tool, "CLICK_ID");
    assert_eq!(dcid.args["double"], true);

    let cui = parse_ril_command("click_ui \"Fill with color\"").unwrap();
    assert_eq!(cui.tool, "CLICK_UI");
    assert_eq!(cui.args["name"], "Fill with color");

    let foc = parse_ril_command("focus \"Paint\"").unwrap();
    assert_eq!(foc.tool, "FOCUS_WINDOW");
    assert_eq!(foc.args["title_query"], "Paint");

    let paren = parse_ril_command("click (512, 340)").unwrap();
    assert_eq!(paren.args["x"], 512);
    assert_eq!(paren.args["y"], 340);

    let drw = parse_ril_command("draw 300,500 500,500 500,700").unwrap();
    assert_eq!(drw.tool, "DRAW_PATH");
    assert_eq!(drw.args["points"].as_array().unwrap().len(), 3);

    let mv = parse_ril_command("move 120,240").unwrap();
    assert_eq!(mv.tool, "MOVE_MOUSE");

    let drg = parse_ril_command("drag 100,200 400,500").unwrap();
    assert_eq!(drg.tool, "DRAG_MOUSE");
    assert_eq!(drg.args["x2"], 400);

    let done = parse_ril_command("done \"House verified\"").unwrap();
    assert_eq!(done.tool, "DONE");
    assert_eq!(done.args["summary"], "House verified");
    // parse_ril_plan excludes DONE steps
    assert!(parse_ril_plan("«done \"ok\"»").is_none());
}
