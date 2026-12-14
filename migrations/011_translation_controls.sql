ALTER TABLE agent_tasks ADD COLUMN control TEXT NOT NULL DEFAULT ''
    CHECK(control IN ('','pausing','paused','cancelling','cancelled'));
ALTER TABLE jobs ADD COLUMN control TEXT NOT NULL DEFAULT ''
    CHECK(control IN ('','pausing','paused','cancelling','cancelled'));
ALTER TABLE jobs ADD COLUMN translation_agent_id INTEGER REFERENCES agent_tasks(id) ON DELETE SET NULL;
CREATE INDEX translation_agent_children ON jobs(translation_agent_id) WHERE translation_agent_id IS NOT NULL;

-- Associate PDF delivery jobs created before the upgrade. Standalone chapters keep their own controls.
UPDATE jobs SET translation_agent_id=coalesce(
    (SELECT a.id FROM agent_tasks a WHERE a.paper_id=jobs.paper_id AND a.role='translation'
     AND a.body_job_id=jobs.id ORDER BY a.id DESC LIMIT 1),
    (SELECT a.id FROM agent_tasks a WHERE a.paper_id=jobs.paper_id AND a.role='translation'
     AND a.include_body=1 AND a.stage='layout' AND a.state IN ('queued','running')
     AND jobs.status IN ('queued','running','waiting_retry') ORDER BY a.id DESC LIMIT 1)
) WHERE type='body_translate' AND json_extract(scope_json,'$.delivery')='pdf';
