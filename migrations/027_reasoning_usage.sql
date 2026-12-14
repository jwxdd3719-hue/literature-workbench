ALTER TABLE tex_usage ADD COLUMN reasoning_tokens INTEGER;
ALTER TABLE tex_usage ADD COLUMN reasoning_parameters TEXT;
ALTER TABLE jobs ADD COLUMN model_binding TEXT;
ALTER TABLE agent_tasks ADD COLUMN model_binding TEXT;
ALTER TABLE ref_runs ADD COLUMN model_binding TEXT;
ALTER TABLE ref_calls ADD COLUMN reasoning_tokens INTEGER;
ALTER TABLE ref_calls ADD COLUMN reasoning_parameters TEXT;
ALTER TABLE ref_calls ADD COLUMN error_code TEXT;
