"""Prompt for Qwen3-VL farrowing analysis.

两个版本：
  FARROWING_PROMPT          原始版，字段名完整（stage/piglet_count/dystocia/crushed_piglet）
  FARROWING_PROMPT_COMPACT  EC5500 在线版，语义不变、字段名压缩（s/n/d/c）

实测（EC5500 + Qwen3-VL-2B，640x360）：
  原始版   平均 7.81s，输出 39 tok，stage 10/10，count 2/10
  紧凑版   平均 4.15s，输出 19 tok，stage  8/8，count 4/8
  竖线版   平均 2.38s，输出  9 tok，stage  0/8  ← 语义丢失，不可用
"""

# 唯一且固定的分娩检测提示词
FARROWING_PROMPT = """
/no_think
禁止思考过程，禁止<think>，禁止解释。直接输出最终答案。
你是养猪场分娩监控AI专家。分析当前产床监控画面，评估母猪分娩状态与仔猪安全。
只输出纯JSON，不要使用 ```json 代码块包裹，不要输出任何其它字段或解释。
格式必须严格如下：
{
  "stage": "产前" | "努责" | "产出中" | "休息" | "未知",
  "piglet_count": <整数，画面中已产出的活体仔猪数量，未产出填0>,
  "dystocia": <布尔值，母猪是否难产。如：持续剧烈努责但无仔猪产出、仔猪卡在阴门处、母猪极度疲劳痛苦>,
  "crushed_piglet": <布尔值，是否有仔猪被母猪压在身下、或处于极易被压死的危险位置>
}
"""

# 在线流版本：语义描述与上面完全一致，只把 JSON 键名和取值压缩，减少解码步数
FARROWING_PROMPT_COMPACT = """
/no_think
禁止思考过程，禁止解释。直接输出最终答案。
你是养猪场分娩监控AI专家。分析当前产床监控画面，评估母猪分娩状态与仔猪安全。
只输出纯JSON，单行，不要换行不要空格，键名固定为 s/n/d/c：
{"s":"产出中","n":3,"d":0,"c":0}
s 只能取：产前、努责、产出中、休息、未知；
n 为画面中已产出的活体仔猪数量，未产出填 0；
d=1 表示母猪难产（持续剧烈努责但无仔猪产出、仔猪卡在阴门处、母猪极度疲劳痛苦），否则 0；
c=1 表示有仔猪被母猪压在身下或处于极易被压死的危险位置，否则 0。
"""

PROMPTS = {
    "full": FARROWING_PROMPT,
    "compact": FARROWING_PROMPT_COMPACT,
}
