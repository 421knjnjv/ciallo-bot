"""All numeric and wording constants for emotion-core v1.0.

The module deliberately contains data only.  In particular it does not read the
wall clock, so every state transition remains externally time-driven.
"""

SCHEMA_VERSION = 1
RULE_VERSION = "emotion-core.v1.0"
VERSION = "1.0"

# Continuous state -----------------------------------------------------------
BASELINE = B = (0.20, 0.45, 0.45)
TAU = TAU_MINUTES = (25.0, 180.0, 35.0)
STATE_KEYS = ("S", "W", "J")

# Full-strength signal vectors, in (S, W, J) order.
DELTAS = {
    "insult": (0.14, 0.00, 0.00),
    "tease": (0.04, 0.00, 0.00),
    "thanks": (0.00, 0.10, 0.00),
    "care": (0.00, 0.10, 0.00),
    "meme": (0.00, 0.00, 0.12),
    "praise": (0.00, 0.00, 0.08),
    "apologize": (-0.20, 0.05, 0.00),
    "deescalate": (-0.10, 0.04, 0.08),
    "question": (0.00, 0.00, 0.00),
    "distress": (0.00, 0.00, 0.00),
}

SIGNALS = tuple(DELTAS)
NEGATIVE_SIGNALS = ("insult",)
PLAYFUL_SIGNALS = ("tease",)

# Dynamics -------------------------------------------------------------------
DOSE_WINDOW_MS = 10 * 60 * 1000
DOSE_EPSILON = 1e-12
MAX_ABS_DELTA_PER_EVENT = 0.25
STATE_MIN = 0.0
STATE_MAX = 1.0

# Clustering -----------------------------------------------------------------
GAP_SAMPLES = 32
GAP_WINDOW_MULTIPLIER = 6.0
GAP_WINDOW_MIN_S = 120.0
GAP_WINDOW_MAX_S = 900.0
GAP_DEFAULT_S = 300.0
GAP_SAMPLE_THRESHOLD = 8
CLUSTER_MIN_STRENGTH = 0.5
CLUSTER_MIN_EVENTS = 2

# Relations / quota ----------------------------------------------------------
FAMILIARITY_SCALE = 8.0
FAMILIARITY_THRESHOLD = 0.60
DIRECT_DAILY_CAP = 3
FAMILIARITY_WINDOW_DAYS = 60
RELATION_IDLE_DAYS = 30
QUOTA_PER_TURNS = 8
QUOTA_MAX = 1
PERMIT_OPERATORS = ("irony", "tsundere")

# Readout thresholds ---------------------------------------------------------
RESTRAINED_S = 0.38
CARE_W = 0.53
LIGHT_J = 0.53
WARMTH_THRESHOLD = 0.47
WARMTH_GAIN = 0.20
WARMTH_CAP = 0.04
REPAIR_S = 0.24
REPAIR_WINDOW_MS = 8 * 60 * 1000
REPAIR_FOLLOWUP_ROUNDS = 2
PROTECT_MS = 30 * 60 * 1000
P_MIN = -0.03
P_MAX = 0.03

G_MARK_SENTENCE = 0.70

# D_t values (six short-circuit tiers) ---------------------------------------
D_SERIOUS = "serious_plain"
D_REPAIR = "repair_plain"
D_RESTRAINED = "restrained"
D_IRONY = "irony"
D_TSUNDERE = "tsundere"
D_DAILY = "daily_plain"
D_TIERS = (D_SERIOUS, D_REPAIR, D_RESTRAINED, D_IRONY, D_TSUNDERE, D_DAILY)

OP_PLAIN = "plain"
OP_RESTRAINED = "restrained"
OP_IRONY = "irony"
OP_TSUNDERE = "tsundere"

# Rendering ------------------------------------------------------------------
PROMPT_TEMPLATE = (
    "以平常身份回应当前发言。先答实际问题，保留必要事实、步骤和称呼。"
    "{语气句}按原有安全规则处理求助。不要用心情拒答、索取安慰或透露别处的人和事。"
)
TONE_SENTENCES = {
    "micro_light": "结尾可以轻松一点，用具体措辞和态度带出情绪，别只靠表情装饰",
    "light": "可以顺着本轮的梗接一句，把情绪落在具体措辞和态度上，别只靠表情符号",
    "repair": "接住对方提出的下一步，直接往下谈",
    "restrained": "省去寒暄，具体指出需要停止的行为，把答复说完整",
}
DISTRESS_BLOCK = (
    "先确认对方当下安全，不评判、不追问细节；建议立刻联系可信任的人或当地紧急援助。"
)
IRONY_DECORATION = "这梗可真新鲜"
TSUNDERE_DECORATION = "才没特意准备"
DECORATION_MIN_BODY_CHARS = 8
DECORATION_ANCHORS = ("meme_anchor", "help_anchor")

# Store / replay -------------------------------------------------------------
MAX_STATE_FILE_BYTES = 64 * 1024
REPLAY_TTL_DAYS = 7
RECENT_TTL_MS = 7 * 24 * 60 * 60 * 1000
HMAC_SECRET = b"emotion-core-v1.0-local-hmac-secret"
ATOMIC_FILE_MODE = 0o600

