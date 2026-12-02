-- 母石撤回（观测撤回）与切片换号血缘、运行撤回处置状态。
-- 撤回以母石为单位确认；换过号的切片通过身份组（现号 + 旧号/别名）一并命中。

CREATE TABLE withdrawals (
    id uuid PRIMARY KEY,
    parent_stone text NOT NULL CHECK (char_length(btrim(parent_stone)) BETWEEN 1 AND 64),
    reason text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT 'confirmed' CHECK (status IN ('confirmed')),
    idempotency_key text,
    request_hash char(64) NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload) = 'object'),
    requested_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    confirmed_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (requested_by, idempotency_key)
);
CREATE INDEX withdrawals_parent_recent ON withdrawals (parent_stone, created_at DESC, id DESC);
CREATE INDEX withdrawals_replay ON withdrawals (requested_by, request_hash);

-- 母石 -> 切片身份登记：slice_key 为母石内规范切片，current_id 为当前批次使用的观测号，
-- former_ids 保存换过的旧号（含历次重编号）。
CREATE TABLE parent_stone_slices (
    parent_stone text NOT NULL,
    slice_key text NOT NULL,
    current_id text,
    former_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(former_ids) = 'array'),
    registered_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (parent_stone, slice_key)
);
CREATE INDEX parent_stone_slices_current ON parent_stone_slices (parent_stone, current_id);

-- 当前生效的撤回观测覆盖层：一个批次内的某个观测号至多被撤回一次。
-- 所有读取路径都以本表为准过滤被撤切片读数。
CREATE TABLE withdrawn_observations (
    dataset_id uuid NOT NULL REFERENCES datasets(id) ON DELETE CASCADE,
    observation_id text NOT NULL,
    parent_stone text NOT NULL,
    slice_key text NOT NULL,
    matched_via text NOT NULL CHECK (matched_via IN ('current', 'former', 'alias', 'registry')),
    first_withdrawal_id uuid NOT NULL REFERENCES withdrawals(id),
    withdrawn_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (dataset_id, observation_id)
);
CREATE INDEX withdrawn_obs_parent_slice ON withdrawn_observations (parent_stone, slice_key);
CREATE INDEX withdrawn_obs_observation ON withdrawn_observations (observation_id);
CREATE INDEX withdrawn_obs_withdrawal ON withdrawn_observations (first_withdrawal_id);

-- 每张撤回单与具体命中观测的明细（含跨批次解析结果），用于回读与审计。
-- dataset_id 可为 NULL：撤回声明的旧号在任何批次中都尚不存在时，仍登记为未解析身份。
CREATE TABLE withdrawal_members (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    withdrawal_id uuid NOT NULL REFERENCES withdrawals(id) ON DELETE CASCADE,
    dataset_id uuid REFERENCES datasets(id) ON DELETE CASCADE,
    observation_id text NOT NULL,
    parent_stone text NOT NULL,
    slice_key text NOT NULL,
    matched_via text NOT NULL CHECK (matched_via IN ('current', 'former', 'alias', 'registry')),
    resolved boolean NOT NULL DEFAULT true,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (withdrawal_id, dataset_id, observation_id)
);
CREATE INDEX withdrawal_members_dataset ON withdrawal_members (dataset_id, observation_id);
CREATE INDEX withdrawal_members_withdrawal ON withdrawal_members (withdrawal_id);

-- 每个运行针对撤回覆盖层的处置结论（由撤回确认与运行完成两条路径幂等收敛）。
-- scope: 被撤切片在该运行中的使用位置；release_status: 发布闸门状态。
CREATE TABLE run_withdrawal_states (
    run_id uuid PRIMARY KEY REFERENCES runs(id) ON DELETE CASCADE,
    withdrawal_id uuid REFERENCES withdrawals(id),
    scope text NOT NULL CHECK (scope IN ('unaffected', 'holdout_only', 'training_used')),
    release_status text NOT NULL CHECK (release_status IN ('active', 'pending', 'continued', 'halted')),
    reason_code text NOT NULL,
    threshold numeric(6, 2) NOT NULL DEFAULT 3.5,
    original_mae numeric(12, 6),
    remaining_holdout integer,
    recomputed_mae numeric(12, 6),
    eligible boolean,
    removed_ids jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(removed_ids) = 'array'),
    detail jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object'),
    adjudicated_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX run_withdrawal_status ON run_withdrawal_states (release_status);
