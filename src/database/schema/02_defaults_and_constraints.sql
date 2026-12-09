-- Tomori schema part 2/3: sequence column defaults, PRIMARY KEY, and UNIQUE constraints.

--
-- Name: acceptance_records id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acceptance_records ALTER COLUMN id SET DEFAULT nextval('public.acceptance_records_id_seq'::regclass);


--
-- Name: account_roles id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.account_roles ALTER COLUMN id SET DEFAULT nextval('public.account_roles_id_seq'::regclass);


--
-- Name: accounts id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts ALTER COLUMN id SET DEFAULT nextval('public.accounts_id_seq'::regclass);


--
-- Name: audit_logs id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_logs ALTER COLUMN id SET DEFAULT nextval('public.audit_logs_id_seq'::regclass);


--
-- Name: business_rules id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_rules ALTER COLUMN id SET DEFAULT nextval('public.business_rules_id_seq'::regclass);


--
-- Name: dispatch_records id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatch_records ALTER COLUMN id SET DEFAULT nextval('public.dispatch_records_id_seq'::regclass);


--
-- Name: facility_assets id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.facility_assets ALTER COLUMN id SET DEFAULT nextval('public.facility_assets_id_seq'::regclass);


--
-- Name: fault_evidences id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_evidences ALTER COLUMN id SET DEFAULT nextval('public.fault_evidences_id_seq'::regclass);


--
-- Name: fault_tickets id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets ALTER COLUMN id SET DEFAULT nextval('public.fault_tickets_id_seq'::regclass);


--
-- Name: lighting_points id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.lighting_points ALTER COLUMN id SET DEFAULT nextval('public.lighting_points_id_seq'::regclass);


--
-- Name: maintenance_regions id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_regions ALTER COLUMN id SET DEFAULT nextval('public.maintenance_regions_id_seq'::regclass);


--
-- Name: material_usages id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.material_usages ALTER COLUMN id SET DEFAULT nextval('public.material_usages_id_seq'::regclass);


--
-- Name: notification_tasks id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_tasks ALTER COLUMN id SET DEFAULT nextval('public.notification_tasks_id_seq'::regclass);


--
-- Name: repair_processes id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.repair_processes ALTER COLUMN id SET DEFAULT nextval('public.repair_processes_id_seq'::regclass);


--
-- Name: rework_orders id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rework_orders ALTER COLUMN id SET DEFAULT nextval('public.rework_orders_id_seq'::regclass);


--
-- Name: roles id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.roles ALTER COLUMN id SET DEFAULT nextval('public.roles_id_seq'::regclass);


--
-- Name: scope_authorizations id; Type: DEFAULT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.scope_authorizations ALTER COLUMN id SET DEFAULT nextval('public.scope_authorizations_id_seq'::regclass);


--


--
-- Name: acceptance_records pk_acceptance_records; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acceptance_records
    ADD CONSTRAINT pk_acceptance_records PRIMARY KEY (id);


--
-- Name: account_roles pk_account_roles; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.account_roles
    ADD CONSTRAINT pk_account_roles PRIMARY KEY (id);


--
-- Name: accounts pk_accounts; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT pk_accounts PRIMARY KEY (id);


--
-- Name: audit_logs pk_audit_logs; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.audit_logs
    ADD CONSTRAINT pk_audit_logs PRIMARY KEY (id);


--
-- Name: business_rules pk_business_rules; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_rules
    ADD CONSTRAINT pk_business_rules PRIMARY KEY (id);


--
-- Name: dispatch_records pk_dispatch_records; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.dispatch_records
    ADD CONSTRAINT pk_dispatch_records PRIMARY KEY (id);


--
-- Name: facility_assets pk_facility_assets; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.facility_assets
    ADD CONSTRAINT pk_facility_assets PRIMARY KEY (id);


--
-- Name: fault_evidences pk_fault_evidences; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_evidences
    ADD CONSTRAINT pk_fault_evidences PRIMARY KEY (id);


--
-- Name: fault_tickets pk_fault_tickets; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets
    ADD CONSTRAINT pk_fault_tickets PRIMARY KEY (id);


--
-- Name: lighting_points pk_lighting_points; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.lighting_points
    ADD CONSTRAINT pk_lighting_points PRIMARY KEY (id);


--
-- Name: maintenance_regions pk_maintenance_regions; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_regions
    ADD CONSTRAINT pk_maintenance_regions PRIMARY KEY (id);


--
-- Name: material_usages pk_material_usages; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.material_usages
    ADD CONSTRAINT pk_material_usages PRIMARY KEY (id);


--
-- Name: notification_tasks pk_notification_tasks; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.notification_tasks
    ADD CONSTRAINT pk_notification_tasks PRIMARY KEY (id);


--
-- Name: operation_epoch pk_operation_epoch; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.operation_epoch
    ADD CONSTRAINT pk_operation_epoch PRIMARY KEY (id);


--
-- Name: repair_processes pk_repair_processes; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.repair_processes
    ADD CONSTRAINT pk_repair_processes PRIMARY KEY (id);


--
-- Name: rework_orders pk_rework_orders; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rework_orders
    ADD CONSTRAINT pk_rework_orders PRIMARY KEY (id);


--
-- Name: roles pk_roles; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.roles
    ADD CONSTRAINT pk_roles PRIMARY KEY (id);


--
-- Name: scope_authorizations pk_scope_authorizations; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.scope_authorizations
    ADD CONSTRAINT pk_scope_authorizations PRIMARY KEY (id);


--
-- Name: ticket_operation_fences pk_ticket_operation_fences; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.ticket_operation_fences
    ADD CONSTRAINT pk_ticket_operation_fences PRIMARY KEY (epoch, owner_account_id, ticket_id);


--
-- Name: acceptance_records uq_acceptance_records_repair_process_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.acceptance_records
    ADD CONSTRAINT uq_acceptance_records_repair_process_id UNIQUE (repair_process_id);


--
-- Name: account_roles uq_account_roles_account_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.account_roles
    ADD CONSTRAINT uq_account_roles_account_id UNIQUE (account_id);


--
-- Name: account_roles uq_account_roles_account_id_role_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.account_roles
    ADD CONSTRAINT uq_account_roles_account_id_role_id UNIQUE (account_id, role_id);


--
-- Name: accounts uq_accounts_employee_no; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT uq_accounts_employee_no UNIQUE (employee_no);


--
-- Name: accounts uq_accounts_username; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.accounts
    ADD CONSTRAINT uq_accounts_username UNIQUE (username);


--
-- Name: business_rules uq_business_rules_code_version; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.business_rules
    ADD CONSTRAINT uq_business_rules_code_version UNIQUE (rule_code, version);


--
-- Name: facility_assets uq_facility_assets_asset_code; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.facility_assets
    ADD CONSTRAINT uq_facility_assets_asset_code UNIQUE (asset_code);


--
-- Name: fault_evidences uq_fault_evidences_sha256_per_ticket; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_evidences
    ADD CONSTRAINT uq_fault_evidences_sha256_per_ticket UNIQUE (ticket_id, sha256);


--
-- Name: fault_tickets uq_fault_tickets_ticket_no; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.fault_tickets
    ADD CONSTRAINT uq_fault_tickets_ticket_no UNIQUE (ticket_no);


--
-- Name: lighting_points uq_lighting_points_point_code; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.lighting_points
    ADD CONSTRAINT uq_lighting_points_point_code UNIQUE (point_code);


--
-- Name: maintenance_regions uq_maintenance_regions_region_code; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.maintenance_regions
    ADD CONSTRAINT uq_maintenance_regions_region_code UNIQUE (region_code);


--
-- Name: material_usages uq_material_usages_repair_code; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.material_usages
    ADD CONSTRAINT uq_material_usages_repair_code UNIQUE (repair_process_id, material_code);


--
-- Name: repair_processes uq_repair_processes_completion_identity; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.repair_processes
    ADD CONSTRAINT uq_repair_processes_completion_identity UNIQUE (id, dispatch_record_id, ticket_id, technician_account_id, electrical_safety_checked);


--
-- Name: repair_processes uq_repair_processes_dispatch_record_id; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.repair_processes
    ADD CONSTRAINT uq_repair_processes_dispatch_record_id UNIQUE (dispatch_record_id);


--
-- Name: rework_orders uq_rework_orders_rework_no; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rework_orders
    ADD CONSTRAINT uq_rework_orders_rework_no UNIQUE (rework_no);


--
-- Name: rework_orders uq_rework_orders_ticket_round; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.rework_orders
    ADD CONSTRAINT uq_rework_orders_ticket_round UNIQUE (ticket_id, round_no);


--
-- Name: roles uq_roles_code; Type: CONSTRAINT; Schema: public; Owner: -
--

ALTER TABLE ONLY public.roles
    ADD CONSTRAINT uq_roles_code UNIQUE (code);
