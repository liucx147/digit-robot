from digit_robot.v3.conversation import ConversationMemory


def turn(memory, history, user, assistant="收到。", *, commit=True):
    plan = memory.prepare([*history, {"role": "user", "content": user}], commit=commit)
    return plan, [*plan.retained, {"role": "assistant", "content": assistant}]


def request_text(plan):
    return "\n".join(message["content"] for message in plan.messages)


def test_uses_multiple_prior_turns_to_answer_current_question():
    memory = ConversationMemory()
    history = [{"role": "system", "content": "简洁地回复用户。"}]
    _, history = turn(memory, history, "我正在研究资源受限环境下的语音交互模型压缩与推理优化。")
    _, history = turn(memory, history, "我现在使用 Qwen3-ASR 和 Qwen3-TTS。")
    _, history = turn(memory, history, "我希望降低端侧推理延迟，同时提高长语句识别准确率。")
    plan, _ = turn(memory, history, "你觉得我现在最应该优先优化哪个部分？")

    prompt = request_text(plan)
    assert "资源受限" in prompt
    assert "Qwen3-ASR" in prompt and "Qwen3-TTS" in prompt
    assert "端侧推理延迟" in prompt and "长语句识别准确率" in prompt
    assert plan.messages[-1]["content"] == "你觉得我现在最应该优先优化哪个部分？"


def test_recalls_an_older_numbered_proposal_without_mixing_topics():
    memory = ConversationMemory()
    history = [{"role": "system", "content": "简洁地回复用户。"}]
    _, history = turn(
        memory, history, "Qwen3-ASR 项目有哪些量化候选？",
        "1. 全模型 INT8。2. 保留敏感层 FP16，其余层 INT8。",
    )
    _, history = turn(memory, history, "我们确定采用 Vivian 音色。流式合成还有待验证。")
    new_subject, _ = turn(memory, history, "你觉得咖啡豆要怎么烘焙？", commit=False)
    unrelated, history = turn(memory, history, "换个话题，聊咖啡烘焙。")
    for question in ("咖啡好喝吗？", "中烘咖啡适合手冲吗？", "咖啡豆怎样保存？", "咖啡要磨多细？"):
        _, history = turn(memory, history, question)
    plan, _ = turn(memory, history, "之前 Qwen3-ASR 项目的第二种方法有什么问题？")

    assert "Vivian" not in request_text(new_subject)
    assert "Qwen3-ASR" not in request_text(unrelated)
    assert "保留敏感层 FP16" in request_text(plan)
    assert "讨论方案" in request_text(plan)
    assert "咖啡" not in request_text(plan)
    assert len(plan.retained) <= 8


def test_user_correction_replaces_the_old_constraint_and_preserves_status():
    memory = ConversationMemory()
    history = [{"role": "system", "content": "简洁地回复用户。"}]
    _, history = turn(memory, history, "数字人项目预算500元。我们确定采用 Vivian 音色。流式合成还有待验证。")
    _, history = turn(memory, history, "更正一下，数字人项目预算不是500元，而是300元。")
    plan, _ = turn(memory, history, "继续数字人项目，预算和音色确定了什么？")

    prompt = request_text(plan)
    assert "300元" in prompt and "500元" not in prompt
    assert "已确定" in prompt and "Vivian" in prompt
    assert "待确认" in prompt and "流式合成" in prompt


def test_unknown_reference_and_speculation_do_not_create_history():
    memory = ConversationMemory()
    history = [{"role": "system", "content": "简洁地回复用户。"}]
    speculative, _ = turn(memory, history, "我们的模型叫 Nova-ASR。", commit=False)
    unknown, _ = turn(memory, history, "我之前提到的模型叫什么？")
    fresh, _ = turn(ConversationMemory(), history, "第二种方法是什么？")
    priority, _ = turn(ConversationMemory(), history, "你觉得我现在最应该优先优化哪个部分？")

    assert "Nova-ASR" in request_text(speculative)
    assert "Nova-ASR" not in request_text(unknown)
    assert "未找到" in request_text(unknown)
    assert "未找到" in request_text(fresh)
    assert "确认用户所指的对象或目标" in request_text(priority)


def test_uses_options_the_user_proposed_and_keeps_tentative_changes_tentative():
    memory = ConversationMemory()
    history = [{"role": "system", "content": "简洁地回复用户。"}]
    _, history = turn(
        memory, history,
        "边缘计算项目预算500元。方案一：用小模型。方案二：将权重压缩成4位。",
    )
    _, history = turn(memory, history, "如果边缘计算项目预算改成300元，会怎样？")
    plan, _ = turn(memory, history, "边缘计算项目的第二种方法和预算是多少？")

    prompt = request_text(plan)
    assert "讨论方案（第2种）：将权重压缩成4位" in prompt
    assert "限制条件：边缘计算项目预算500元" in prompt
    assert "待确认：如果边缘计算项目预算改成300元" in prompt


def test_standalone_long_input_does_not_require_prior_context_for_time_words():
    plan, _ = turn(
        ConversationMemory(), [{"role": "system", "content": "简洁地回复用户。"}],
        "我之前在展厅做过一次访客导览测试。当时背景噪声很大，什么样的录音适合用来测识别准确率？",
    )
    assert "未找到可确认的指代" not in request_text(plan)


def test_numbered_follow_up_uses_the_most_recent_options_for_the_topic():
    memory = ConversationMemory()
    history = [{"role": "system", "content": "简洁地回复用户。"}]
    _, history = turn(
        memory, history, "数字人项目有哪些部署方案？",
        "1. 在实验室服务器推理。2. 把模型安在陪测电脑上。",
    )
    _, history = turn(
        memory, history, "数字人项目现在要离线验收，再给两种部署方案。",
        "1. 用独立显卡运行。2. 同机分时运行三套模型。",
    )
    plan, _ = turn(memory, history, "数字人项目的第二种方法长处是什么？")

    prompt = request_text(plan)
    assert "第2种）：同机分时运行三套模型" in prompt
    assert "陪测电脑" not in prompt
