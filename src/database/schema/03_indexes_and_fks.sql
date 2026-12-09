-- Tomori schema part 3/3: indexes, FOREIGN KEY constraints, and operation_epoch singleton.

--
-- Name: ix_acceptance_records_inspector; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_acceptance_records_inspector ON public.acceptance_records USING btree (inspector_account_id, accepted_at DESC);


--
-- Name: ix_acceptance_records_ticket_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_acceptance_records_ticket_id ON public.acceptance_records USING btree (ticket_id, accepted_at DESC);


--
-- Name: ix_account_roles_role_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_account_roles_role_id ON public.account_roles USING btree (role_id);


--
-- Name: ix_accounts_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_accounts_status ON public.accounts USING btree (status) WHERE ((status)::text = 'ACTIVE'::text);


--
-- Name: ix_audit_logs_action_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_logs_action_created ON public.audit_logs USING btree (action, created_at DESC);


--
-- Name: ix_audit_logs_actor_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_logs_actor_created ON public.audit_logs USING btree (actor_account_id, created_at DESC);


--
-- Name: ix_audit_logs_created_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_logs_created_at ON public.audit_logs USING btree (created_at DESC);


--
-- Name: ix_audit_logs_request_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_logs_request_id ON public.audit_logs USING btree (request_id);


--
-- Name: ix_audit_logs_resource; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_logs_resource ON public.audit_logs USING btree (resource_type, resource_id);


--
-- Name: ix_audit_logs_ticket_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_audit_logs_ticket_id ON public.audit_logs USING btree (ticket_id, created_at) WHERE (ticket_id IS NOT NULL);


--
-- Name: ix_dispatch_records_completed_repair_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_dispatch_records_completed_repair_id ON public.dispatch_records USING btree (completed_repair_id) WHERE (completed_repair_id IS NOT NULL);


--
-- Name: ix_dispatch_records_region_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_dispatch_records_region_id ON public.dispatch_records USING btree (region_id, dispatched_at DESC);


--
-- Name: ix_dispatch_records_technician_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_dispatch_records_technician_active ON public.dispatch_records USING btree (technician_account_id, status, accept_deadline_at) WHERE ((status)::text = ANY ((ARRAY['PENDING_ACCEPT'::character varying, 'ACCEPTED'::character varying])::text[]));


--
-- Name: ix_dispatch_records_ticket_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_dispatch_records_ticket_id ON public.dispatch_records USING btree (ticket_id, dispatched_at DESC);


--
-- Name: ix_facility_assets_lighting_point_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_facility_assets_lighting_point_id ON public.facility_assets USING btree (lighting_point_id);


--
-- Name: ix_fault_evidences_analysis_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_evidences_analysis_id ON public.fault_evidences USING btree (analysis_id);


--
-- Name: ix_fault_evidences_annotated_image_url_md5; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_evidences_annotated_image_url_md5 ON public.fault_evidences USING btree (md5(ltrim(regexp_replace(replace((ai_result_json ->> 'annotated_image_url'::text), chr(92), '/'::text), '(/[.]?)+/'::text, '/'::text, 'g'::text), './'::text)));


--
-- Name: ix_fault_evidences_storage_path_md5; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_evidences_storage_path_md5 ON public.fault_evidences USING btree (md5(ltrim(regexp_replace(replace((storage_path)::text, chr(92), '/'::text), '(/[.]?)+/'::text, '/'::text, 'g'::text), './'::text)));


--
-- Name: ix_fault_evidences_ticket_id_type; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_evidences_ticket_id_type ON public.fault_evidences USING btree (ticket_id, evidence_type);


--
-- Name: ix_fault_tickets_created_at; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_tickets_created_at ON public.fault_tickets USING btree (created_at DESC);


--
-- Name: ix_fault_tickets_lighting_point_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_tickets_lighting_point_id ON public.fault_tickets USING btree (lighting_point_id);


--
-- Name: ix_fault_tickets_manual_review; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_tickets_manual_review ON public.fault_tickets USING btree (region_id, updated_at) WHERE ((status)::text = 'MANUAL_REVIEW'::text);


--
-- Name: ix_fault_tickets_pending_candidates; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_tickets_pending_candidates ON public.fault_tickets USING btree (region_id, ai_max_confidence DESC) WHERE ((status)::text = 'AI_CANDIDATE_PENDING'::text);


--
-- Name: ix_fault_tickets_pending_dispatch; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_tickets_pending_dispatch ON public.fault_tickets USING btree (region_id, priority, created_at) WHERE ((status)::text = ANY ((ARRAY['PENDING_DISPATCH'::character varying, 'REWORK_PENDING_DISPATCH'::character varying])::text[]));


--
-- Name: ix_fault_tickets_reporter_account_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_tickets_reporter_account_id ON public.fault_tickets USING btree (reporter_account_id);


--
-- Name: ix_fault_tickets_sla_scan; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_fault_tickets_sla_scan ON public.fault_tickets USING btree (is_sla_overdue, response_deadline_at, repair_deadline_at) WHERE ((status)::text <> ALL ((ARRAY['CLOSED'::character varying, 'CANCELLED'::character varying, 'AI_CANDIDATE_PENDING'::character varying])::text[]));


--
-- Name: ix_lighting_points_region_id_status; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_lighting_points_region_id_status ON public.lighting_points USING btree (region_id, status);


--
-- Name: ix_lighting_points_road_name; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_lighting_points_road_name ON public.lighting_points USING btree (road_name);


--
-- Name: ix_maintenance_regions_is_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_maintenance_regions_is_active ON public.maintenance_regions USING btree (is_active) WHERE (is_active = true);


--
-- Name: ix_maintenance_regions_parent_region_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_maintenance_regions_parent_region_id ON public.maintenance_regions USING btree (parent_region_id);


--
-- Name: ix_material_usages_ticket_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_material_usages_ticket_id ON public.material_usages USING btree (ticket_id);


--
-- Name: ix_notification_tasks_dead_letter; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_notification_tasks_dead_letter ON public.notification_tasks USING btree (created_at DESC) WHERE ((status)::text = 'DEAD_LETTER'::text);


--
-- Name: ix_notification_tasks_pending_due; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_notification_tasks_pending_due ON public.notification_tasks USING btree (next_retry_at, created_at) WHERE ((status)::text = ANY ((ARRAY['PENDING'::character varying, 'FAILED'::character varying])::text[]));


--
-- Name: ix_notification_tasks_recipient_unread; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_notification_tasks_recipient_unread ON public.notification_tasks USING btree (recipient_account_id, created_at DESC) WHERE (is_read = false);


--
-- Name: ix_notification_tasks_related_ticket_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_notification_tasks_related_ticket_id ON public.notification_tasks USING btree (related_ticket_id);


--
-- Name: ix_repair_processes_technician; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_repair_processes_technician ON public.repair_processes USING btree (technician_account_id, created_at DESC);


--
-- Name: ix_repair_processes_ticket_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_repair_processes_ticket_id ON public.repair_processes USING btree (ticket_id);


--
-- Name: ix_rework_orders_region_id; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_rework_orders_region_id ON public.rework_orders USING btree (region_id, created_at DESC);


--
-- Name: ix_rework_orders_status_created; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_rework_orders_status_created ON public.rework_orders USING btree (status, created_at);


--
-- Name: ix_scope_authorizations_account_id_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_scope_authorizations_account_id_active ON public.scope_authorizations USING btree (account_id) WHERE (is_active = true);


--
-- Name: ix_scope_authorizations_region_type_active; Type: INDEX; Schema: public; Owner: -
--

CREATE INDEX ix_scope_authorizations_region_type_active ON public.scope_authorizations USING btree (region_id, scope_type, is_active);


--
-- Name: uq_audit_logs_idempotency; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_audit_logs_idempotency ON public.audit_logs USING btree (actor_account_id, method, path, idempotency_key) WHERE ((idempotency_key IS NOT NULL) AND (response_status >= 200) AND (response_status < 300));


--
-- Name: uq_business_rules_code_active; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_business_rules_code_active ON public.business_rules USING btree (rule_code) WHERE (is_active = true);


--
-- Name: uq_dispatch_records_active_ticket; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_dispatch_records_active_ticket ON public.dispatch_records USING btree (ticket_id) WHERE ((status)::text = ANY ((ARRAY['PENDING_ACCEPT'::character varying, 'ACCEPTED'::character varying])::text[]));


--
-- Name: uq_fault_tickets_active_point_type; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_fault_tickets_active_point_type ON public.fault_tickets USING btree (lighting_point_id, fault_type) WHERE ((status)::text <> ALL ((ARRAY['CLOSED'::character varying, 'CANCELLED'::character varying])::text[]));


--
-- Name: uq_rework_orders_active_ticket; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_rework_orders_active_ticket ON public.rework_orders USING btree (ticket_id) WHERE ((status)::text <> ALL ((ARRAY['PASSED'::character varying, 'CLOSED_BY_REVIEW'::character varying, 'CANCELLED'::character varying])::text[]));


--
-- Name: uq_scope_authorizations_account_region_type; Type: INDEX; Schema: public; Owner: -
--

CREATE UNIQUE INDEX uq_scope_authorizations_account_region_type ON public.scope_authorizations USING btree (account_id, region_id, scope_type) WHERE (is_active = true);


--
-- Name: acceptance_records fk_acceptance_records_inspector_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acceptance_records
    ADD CONSTRAINT fk_acceptance_records_inspector_account_id_accounts FOREIGN KEY (inspector_account_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: acceptance_records fk_acceptance_records_repair_process_id_repair_processes; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acceptance_records
    ADD CONSTRAINT fk_acceptance_records_repair_process_id_repair_processes FOREIGN KEY (repair_process_id) REFERENCES public.repair_processes(id) ON DELETE RESTRICT;


--
-- Name: acceptance_records fk_acceptance_records_rework_order_id_rework_orders; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acceptance_records
    ADD CONSTRAINT fk_acceptance_records_rework_order_id_rework_orders FOREIGN KEY (rework_order_id) REFERENCES public.rework_orders(id) ON DELETE RESTRICT;


--
-- Name: acceptance_records fk_acceptance_records_ticket_id_fault_tickets; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acceptance_records
    ADD CONSTRAINT fk_acceptance_records_ticket_id_fault_tickets FOREIGN KEY (ticket_id) REFERENCES public.fault_tickets(id) ON DELETE RESTRICT;


--
-- Name: account_roles fk_account_roles_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.account_roles
    ADD CONSTRAINT fk_account_roles_account_id_accounts FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;


--
-- Name: account_roles fk_account_roles_granted_by_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.account_roles
    ADD CONSTRAINT fk_account_roles_granted_by_account_id_accounts FOREIGN KEY (granted_by_account_id) REFERENCES public.accounts(id) ON DELETE SET NULL;


--
-- Name: account_roles fk_account_roles_role_id_roles; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.account_roles
    ADD CONSTRAINT fk_account_roles_role_id_roles FOREIGN KEY (role_id) REFERENCES public.roles(id) ON DELETE RESTRICT;


--
-- Name: accounts fk_accounts_manager_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT fk_accounts_manager_account_id_accounts FOREIGN KEY (manager_account_id) REFERENCES public.accounts(id) ON DELETE SET NULL;


--
-- Name: audit_logs fk_audit_logs_actor_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_logs
    ADD CONSTRAINT fk_audit_logs_actor_account_id_accounts FOREIGN KEY (actor_account_id) REFERENCES public.accounts(id) ON DELETE SET NULL;


--
-- Name: business_rules fk_business_rules_created_by_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_rules
    ADD CONSTRAINT fk_business_rules_created_by_account_id_accounts FOREIGN KEY (created_by_account_id) REFERENCES public.accounts(id) ON DELETE SET NULL;


--
-- Name: dispatch_records fk_dispatch_records_completed_repair_identity; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatch_records
    ADD CONSTRAINT fk_dispatch_records_completed_repair_identity FOREIGN KEY (completed_repair_id, id, ticket_id, technician_account_id, completion_marker) REFERENCES public.repair_processes(id, dispatch_record_id, ticket_id, technician_account_id, electrical_safety_checked) DEFERRABLE INITIALLY DEFERRED;


--
-- Name: dispatch_records fk_dispatch_records_dispatched_by_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatch_records
    ADD CONSTRAINT fk_dispatch_records_dispatched_by_account_id_accounts FOREIGN KEY (dispatched_by_account_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: dispatch_records fk_dispatch_records_rework_order_id_rework_orders; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatch_records
    ADD CONSTRAINT fk_dispatch_records_rework_order_id_rework_orders FOREIGN KEY (rework_order_id) REFERENCES public.rework_orders(id);


--
-- Name: dispatch_records fk_dispatch_records_scope_authorization_id_scope_authorizations; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatch_records
    ADD CONSTRAINT fk_dispatch_records_scope_authorization_id_scope_authorizations FOREIGN KEY (scope_authorization_id) REFERENCES public.scope_authorizations(id) ON DELETE RESTRICT;


--
-- Name: dispatch_records fk_dispatch_records_technician_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatch_records
    ADD CONSTRAINT fk_dispatch_records_technician_account_id_accounts FOREIGN KEY (technician_account_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: dispatch_records fk_dispatch_records_ticket_id_fault_tickets; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatch_records
    ADD CONSTRAINT fk_dispatch_records_ticket_id_fault_tickets FOREIGN KEY (ticket_id) REFERENCES public.fault_tickets(id) ON DELETE RESTRICT;


--
-- Name: facility_assets fk_facility_assets_lighting_point_id_lighting_points; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.facility_assets
    ADD CONSTRAINT fk_facility_assets_lighting_point_id_lighting_points FOREIGN KEY (lighting_point_id) REFERENCES public.lighting_points(id) ON DELETE RESTRICT;


--
-- Name: fault_evidences fk_fault_evidences_ticket_id_fault_tickets; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_evidences
    ADD CONSTRAINT fk_fault_evidences_ticket_id_fault_tickets FOREIGN KEY (ticket_id) REFERENCES public.fault_tickets(id) ON DELETE CASCADE;


--
-- Name: fault_evidences fk_fault_evidences_uploaded_by_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_evidences
    ADD CONSTRAINT fk_fault_evidences_uploaded_by_account_id_accounts FOREIGN KEY (uploaded_by_account_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: fault_tickets fk_fault_tickets_cancelled_by_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets
    ADD CONSTRAINT fk_fault_tickets_cancelled_by_account_id_accounts FOREIGN KEY (cancelled_by_account_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: fault_tickets fk_fault_tickets_confirmed_by_inspector_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets
    ADD CONSTRAINT fk_fault_tickets_confirmed_by_inspector_id_accounts FOREIGN KEY (confirmed_by_inspector_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: fault_tickets fk_fault_tickets_facility_asset_id_facility_assets; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets
    ADD CONSTRAINT fk_fault_tickets_facility_asset_id_facility_assets FOREIGN KEY (facility_asset_id) REFERENCES public.facility_assets(id) ON DELETE SET NULL;


--
-- Name: fault_tickets fk_fault_tickets_lighting_point_id_lighting_points; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets
    ADD CONSTRAINT fk_fault_tickets_lighting_point_id_lighting_points FOREIGN KEY (lighting_point_id) REFERENCES public.lighting_points(id) ON DELETE RESTRICT;


--
-- Name: fault_tickets fk_fault_tickets_region_id_maintenance_regions; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets
    ADD CONSTRAINT fk_fault_tickets_region_id_maintenance_regions FOREIGN KEY (region_id) REFERENCES public.maintenance_regions(id) ON DELETE RESTRICT;


--
-- Name: fault_tickets fk_fault_tickets_reporter_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets
    ADD CONSTRAINT fk_fault_tickets_reporter_account_id_accounts FOREIGN KEY (reporter_account_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: lighting_points fk_lighting_points_region_id_maintenance_regions; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.lighting_points
    ADD CONSTRAINT fk_lighting_points_region_id_maintenance_regions FOREIGN KEY (region_id) REFERENCES public.maintenance_regions(id) ON DELETE RESTRICT;


--
-- Name: maintenance_regions fk_maintenance_regions_parent_region_id_maintenance_regions; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_regions
    ADD CONSTRAINT fk_maintenance_regions_parent_region_id_maintenance_regions FOREIGN KEY (parent_region_id) REFERENCES public.maintenance_regions(id) ON DELETE RESTRICT;


--
-- Name: material_usages fk_material_usages_repair_process_id_repair_processes; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.material_usages
    ADD CONSTRAINT fk_material_usages_repair_process_id_repair_processes FOREIGN KEY (repair_process_id) REFERENCES public.repair_processes(id) ON DELETE CASCADE;


--
-- Name: material_usages fk_material_usages_ticket_id_fault_tickets; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.material_usages
    ADD CONSTRAINT fk_material_usages_ticket_id_fault_tickets FOREIGN KEY (ticket_id) REFERENCES public.fault_tickets(id) ON DELETE RESTRICT;


--
-- Name: notification_tasks fk_notification_tasks_acknowledged_by_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_tasks
    ADD CONSTRAINT fk_notification_tasks_acknowledged_by_account_id_accounts FOREIGN KEY (acknowledged_by_account_id) REFERENCES public.accounts(id) ON DELETE SET NULL;


--
-- Name: notification_tasks fk_notification_tasks_recipient_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_tasks
    ADD CONSTRAINT fk_notification_tasks_recipient_account_id_accounts FOREIGN KEY (recipient_account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;


--
-- Name: notification_tasks fk_notification_tasks_related_dispatch_id_dispatch_records; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_tasks
    ADD CONSTRAINT fk_notification_tasks_related_dispatch_id_dispatch_records FOREIGN KEY (related_dispatch_id) REFERENCES public.dispatch_records(id) ON DELETE CASCADE;


--
-- Name: notification_tasks fk_notification_tasks_related_ticket_id_fault_tickets; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_tasks
    ADD CONSTRAINT fk_notification_tasks_related_ticket_id_fault_tickets FOREIGN KEY (related_ticket_id) REFERENCES public.fault_tickets(id) ON DELETE CASCADE;


--
-- Name: repair_processes fk_repair_processes_dispatch_record_id_dispatch_records; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.repair_processes
    ADD CONSTRAINT fk_repair_processes_dispatch_record_id_dispatch_records FOREIGN KEY (dispatch_record_id) REFERENCES public.dispatch_records(id) ON DELETE RESTRICT;


--
-- Name: repair_processes fk_repair_processes_technician_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.repair_processes
    ADD CONSTRAINT fk_repair_processes_technician_account_id_accounts FOREIGN KEY (technician_account_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: repair_processes fk_repair_processes_ticket_id_fault_tickets; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.repair_processes
    ADD CONSTRAINT fk_repair_processes_ticket_id_fault_tickets FOREIGN KEY (ticket_id) REFERENCES public.fault_tickets(id) ON DELETE RESTRICT;


--
-- Name: rework_orders fk_rework_orders_manual_review_decided_by_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rework_orders
    ADD CONSTRAINT fk_rework_orders_manual_review_decided_by_account_id_accounts FOREIGN KEY (manual_review_decided_by_account_id) REFERENCES public.accounts(id) ON DELETE RESTRICT;


--
-- Name: rework_orders fk_rework_orders_source_acceptance_id_acceptance_records; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rework_orders
    ADD CONSTRAINT fk_rework_orders_source_acceptance_id_acceptance_records FOREIGN KEY (source_acceptance_id) REFERENCES public.acceptance_records(id) ON DELETE RESTRICT;


--
-- Name: rework_orders fk_rework_orders_ticket_id_fault_tickets; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rework_orders
    ADD CONSTRAINT fk_rework_orders_ticket_id_fault_tickets FOREIGN KEY (ticket_id) REFERENCES public.fault_tickets(id) ON DELETE RESTRICT;


--
-- Name: scope_authorizations fk_scope_authorizations_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.scope_authorizations
    ADD CONSTRAINT fk_scope_authorizations_account_id_accounts FOREIGN KEY (account_id) REFERENCES public.accounts(id) ON DELETE CASCADE;


--
-- Name: scope_authorizations fk_scope_authorizations_granted_by_account_id_accounts; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.scope_authorizations
    ADD CONSTRAINT fk_scope_authorizations_granted_by_account_id_accounts FOREIGN KEY (granted_by_account_id) REFERENCES public.accounts(id) ON DELETE SET NULL;


--
-- Name: scope_authorizations fk_scope_authorizations_region_id_maintenance_regions; Type: FK CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.scope_authorizations
    ADD CONSTRAINT fk_scope_authorizations_region_id_maintenance_regions FOREIGN KEY (region_id) REFERENCES public.maintenance_regions(id) ON DELETE RESTRICT;


--
-- PostgreSQL database dump complete
--

-- 迁移 0011 在应用路径写入操作代数单例行；直建库同步初始化，
-- 否则工单写路径按 id=1 读取 epoch 时会报 operation epoch singleton missing。
INSERT INTO public.operation_epoch (id, epoch)
VALUES (1, gen_random_uuid())
ON CONFLICT (id) DO NOTHING;
