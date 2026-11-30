package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/gorilla/mux"
	"gorm.io/gorm"

	"lazymind/core/common"
	"lazymind/core/common/orm"
	corestore "lazymind/core/store"
	"lazymind/core/workflow"
	"lazymind/core/workflow/artifactgraph"
	"lazymind/core/workflow/attempt"
	"lazymind/core/workflow/controlstore"
	workflowexecution "lazymind/core/workflow/execution"
	"lazymind/core/workflow/executor"
	"lazymind/core/workflow/graphengine"
	"lazymind/core/workflow/publication"
	workflowstore "lazymind/core/workflow/store"
)

type rpcRequest struct {
	ID     any             `json:"id"`
	Method string          `json:"method"`
	Params json.RawMessage `json:"params"`
}

type rpcResponse struct {
	ID        any    `json:"id"`
	OK        bool   `json:"ok"`
	Result    any    `json:"result,omitempty"`
	Error     string `json:"error,omitempty"`
	ErrorCode string `json:"error_code,omitempty"`
	LatencyUS int64  `json:"latency_us"`
}

type coreBridge struct {
	db             *orm.DB
	repo           *workflowstore.Repository
	attemptService *attempt.Service
	remoteHandler  executor.RemoteHandler
}

func openCoreDB(dsn string) (*orm.DB, error) {
	db, err := orm.Connect(orm.DriverSQLite, dsn)
	if err != nil {
		return nil, fmt.Errorf("connect sqlite: %w", err)
	}
	models := []any{
		&orm.Conversation{},
		&orm.ChatHistory{},
		&orm.UserChatSettings{},
		&orm.ConversationToolGrant{},
		&orm.LocalWorkspace{},
		&orm.ConversationWorkspaceBinding{},
		&orm.SubAgentTask{},
		&orm.SubAgentStep{},
		&orm.SubAgentArtifact{},
		&orm.TaskCenterTask{},
		&orm.WorkflowDraft{},
		&orm.WorkflowResource{},
		&orm.WorkflowRevision{},
		&orm.WorkflowRevisionEntry{},
		&orm.WorkflowBlob{},
		&orm.UserWorkflowSetting{},
		&orm.WorkflowSession{},
		&orm.WorkflowSessionStep{},
		&orm.WorkflowApprovalPreference{},
		&orm.WorkflowReviewCheckpoint{},
		&orm.WorkflowSlotRevision{},
		&orm.WorkflowHumanArtifact{},
		&orm.WorkflowAttemptInputBinding{},
		&orm.WorkflowInputResource{},
		&orm.WorkflowInputBinding{},
		&orm.WorkflowOutbox{},
		&orm.WorkflowEvent{},
		&orm.WorkflowRouteDecision{},
		&orm.WorkflowTransitionCommand{},
		&orm.WorkflowSlotOrder{},
		&orm.WorkflowStepIntent{},
		&orm.WorkflowHostAction{},
		&orm.WorkflowActionJob{},
		&orm.WorkflowCommand{},
		&orm.WorkflowPreparation{},
		&orm.ExternalAgentWorkflowTask{},
		&orm.ExternalAgentSkillSource{},
		&orm.AsyncJob{},
		&orm.UserDisabledTool{},
		&orm.UserUIPreferences{},
		&orm.DefaultModelProvider{},
		&orm.UserModelProvider{},
		&orm.UserModelProviderGroup{},
		&orm.UserModelProviderGroupModel{},
		&orm.UserSelectedModel{},
		&orm.UserSelectedCloudModel{},
		&orm.UserSelectedProvider{},
	}
	if err := db.AutoMigrate(models...); err != nil {
		return nil, fmt.Errorf("auto migrate: %w", err)
	}
	corestore.Init(db.DB, db.DB, nil)
	return db, nil
}

func attachRemoteAuth(req *http.Request) {
	req.RemoteAddr = "127.0.0.1:0"
	req.Header.Set("X-Workflow-Executor-Id", "evalcore-executor")
	if tok := strings.TrimSpace(os.Getenv("LAZYMIND_WORKFLOW_EXECUTOR_TOKEN")); tok != "" {
		req.Header.Set("Authorization", "Bearer "+tok)
	}
}

func newCoreBridge(db *orm.DB) *coreBridge {
	repo := workflowstore.New(db.DB)
	attempts := attempt.New(db.DB, attempt.Config{LeaseDuration: 30 * time.Minute})
	completionService := &workflowexecution.Service{
		DB:       db.DB,
		Store:    repo,
		Attempts: attempts,
		Contexts: executor.DBContextLoader{DB: db.DB},
	}
	remote := executor.RemoteHandler{
		DB:       db.DB,
		Attempts: attempts,
		Finish: func(ctx context.Context, owner, sessionID, attemptID string, input executor.Completion) error {
			_, err := completionService.Complete(ctx, owner, sessionID, attemptID, input)
			return err
		},
		Contexts:  executor.DBContextLoader{DB: db.DB},
		Artifacts: executor.DBArtifactSink{DB: db.DB},
	}
	return &coreBridge{
		db:             db,
		repo:           repo,
		attemptService: attempts,
		remoteHandler:  remote,
	}
}

func sha256Hex(b []byte) string {
	sum := sha256.Sum256(b)
	return hex.EncodeToString(sum[:])
}

func (b *coreBridge) publishWorkflow(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		WorkflowDir string `json:"workflow_dir"`
		OwnerUserID string `json:"owner_user_id"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.OwnerUserID == "" {
		p.OwnerUserID = "eval-user"
	}
	readRel := func(rel string) ([]byte, error) {
		return os.ReadFile(filepath.Join(p.WorkflowDir, filepath.FromSlash(rel)))
	}
	workflowYAML, err := readRel("workflow.yaml")
	if err != nil {
		return nil, "WORKFLOW_FILE_MISSING", fmt.Errorf("read workflow.yaml: %w", err)
	}
	stateYAML, err := readRel("scenario/state.yml")
	if err != nil {
		return nil, "WORKFLOW_FILE_MISSING", fmt.Errorf("read scenario/state.yml: %w", err)
	}
	scenarioMD, err := readRel("scenario/scenario.md")
	if err != nil {
		return nil, "WORKFLOW_FILE_MISSING", fmt.Errorf("read scenario/scenario.md: %w", err)
	}
	driverMD, _ := readRel("scenario/driver.md")

	compiled := graphengine.Compile(string(workflowYAML), string(stateYAML), string(scenarioMD), graphengine.ProfileRuntimeLoad)
	var errs []graphengine.Diagnostic
	for _, d := range compiled.Diagnostics {
		if d.Severity == "error" {
			errs = append(errs, d)
		}
	}
	if len(errs) > 0 || compiled.Graph == nil {
		return map[string]any{"diagnostics": compiled.Diagnostics}, "COMPILE_FAILED",
			fmt.Errorf("workflow compile failed with %d errors", len(errs))
	}

	workflowID := filepath.Base(p.WorkflowDir)
	for _, line := range strings.Split(string(workflowYAML), "\n") {
		trimmed := strings.TrimSpace(line)
		if strings.HasPrefix(trimmed, "id:") {
			val := strings.TrimSpace(strings.TrimPrefix(trimmed, "id:"))
			val = strings.Trim(val, `"'`)
			if val != "" {
				workflowID = val
			}
			break
		}
	}

	files := map[string][]byte{
		"workflow.yaml":        workflowYAML,
		"scenario/state.yml":   stateYAML,
		"scenario/scenario.md": scenarioMD,
	}
	if len(driverMD) > 0 {
		files["scenario/driver.md"] = driverMD
	}
	_ = filepath.WalkDir(p.WorkflowDir, func(path string, d os.DirEntry, walkErr error) error {
		if walkErr != nil {
			return nil
		}
		if d.IsDir() {
			name := d.Name()
			if name == "__pycache__" || name == ".git" || name == "node_modules" {
				return filepath.SkipDir
			}
			return nil
		}
		rel, rerr := filepath.Rel(p.WorkflowDir, path)
		if rerr != nil {
			return nil
		}
		relSlash := filepath.ToSlash(rel)
		if _, exists := files[relSlash]; exists {
			return nil
		}
		ext := strings.ToLower(filepath.Ext(relSlash))
		if ext == ".md" || ext == ".yaml" || ext == ".yml" || ext == ".json" || ext == ".txt" {
			if body, berr := os.ReadFile(path); berr == nil && len(body) <= 2<<20 {
				files[relSlash] = body
			}
		}
		return nil
	})
	sortedPaths := make([]string, 0, len(files))
	for path := range files {
		sortedPaths = append(sortedPaths, path)
	}
	sort.Strings(sortedPaths)
	treeBuilder := bytes.Buffer{}
	for _, path := range sortedPaths {
		treeBuilder.WriteString(path)
		treeBuilder.WriteString(":")
		treeBuilder.WriteString(sha256Hex(files[path]))
		treeBuilder.WriteString("\n")
	}
	treeHash := sha256Hex(treeBuilder.Bytes())
	now := time.Now().UTC()
	resourceID := "wfres_" + workflowID
	revisionID := "wfrev_" + workflowID + "_" + treeHash[:10]
	workflowRef := "builtin:" + workflowID

	err = b.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		var existing orm.WorkflowResource
		resErr := tx.Where("plugin_id = ?", workflowID).First(&existing).Error
		revNo := int64(1)
		if resErr == nil {
			resourceID = existing.ID
			revNo = existing.Version + 1
			var existingRev orm.WorkflowRevision
			if err := tx.Where("id = ?", revisionID).First(&existingRev).Error; err == nil {
				return tx.Model(&existing).Updates(map[string]any{
					"head_revision_id": revisionID,
					"status":           "active",
					"updated_at":       now,
				}).Error
			}
		} else if !errors.Is(resErr, gorm.ErrRecordNotFound) {
			return resErr
		} else {
			resource := orm.WorkflowResource{
				ID:             resourceID,
				WorkflowRef:    workflowRef,
				WorkflowID:     workflowID,
				OwnerUserID:    p.OwnerUserID,
				OwnerScope:     "builtin",
				SourceType:     "builtin",
				RelativeRoot:   "workflows/" + workflowID,
				Name:           workflowID,
				HeadRevisionID: revisionID,
				Version:        revNo,
				Status:         "active",
				CreatedAt:      now,
				UpdatedAt:      now,
			}
			if err := tx.Create(&resource).Error; err != nil {
				return err
			}
		}

		rev := orm.WorkflowRevision{
			ID:                 revisionID,
			WorkflowResourceID: resourceID,
			RevisionNo:         revNo,
			TreeHash:           treeHash,
			CompiledGraph:      compiled.Graph.JSON(),
			GraphHash:          compiled.Graph.GraphHash,
			GraphSchemaVersion: compiled.Graph.SchemaVersion,
			Message:            "eval publish",
			CreatedBy:          p.OwnerUserID,
			CreatedAt:          now,
		}
		if err := tx.Create(&rev).Error; err != nil {
			return err
		}
		for path, content := range files {
			h := sha256Hex(content)
			blob := orm.WorkflowBlob{
				Hash:      h,
				Size:      int64(len(content)),
				Mime:      "text/plain",
				FileType:  "text",
				Content:   content,
				CreatedAt: now,
			}
			if err := tx.FirstOrCreate(&blob, "hash = ?", h).Error; err != nil {
				return err
			}
			hashCopy := h
			entry := orm.WorkflowRevisionEntry{
				RevisionID: revisionID,
				Path:       path,
				EntryType:  "file",
				BlobHash:   &hashCopy,
				Size:       int64(len(content)),
				Mime:       "text/plain",
				FileType:   "text",
				Mode:       0o644,
			}
			if err := tx.Create(&entry).Error; err != nil {
				return err
			}
		}
		if resErr == nil {
			return tx.Model(&orm.WorkflowResource{}).Where("id = ?", resourceID).Updates(map[string]any{
				"head_revision_id": revisionID,
				"version":          revNo,
				"updated_at":       now,
			}).Error
		}
		return nil
	})
	if err != nil {
		return nil, "PUBLISH_FAILED", err
	}
	return map[string]any{
		"workflow_id":    workflowID,
		"workflow_ref":   workflowRef,
		"revision_id":    revisionID,
		"graph_hash":     compiled.Graph.GraphHash,
		"schema_version": compiled.Graph.SchemaVersion,
		"compiled_graph": compiled.Graph,
		"diagnostics":    compiled.Diagnostics,
	}, "", nil
}

func decodeHTTPJSON(body []byte) any {
	var parsed any
	if err := json.Unmarshal(body, &parsed); err != nil {
		return string(body)
	}
	return parsed
}

func (b *coreBridge) ensureConversation(ctx context.Context, convID, userID string) {
	if convID == "" {
		return
	}
	var existing orm.Conversation
	if err := b.db.WithContext(ctx).Where("id = ?", convID).First(&existing).Error; err == nil {
		return
	}
	conv := orm.Conversation{
		ID:          convID,
		DisplayName: convID,
	}
	conv.CreateUserID = userID
	_ = b.db.WithContext(ctx).Create(&conv).Error
}

func (b *coreBridge) startSession(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var payload map[string]any
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	userID, _ := payload["user_id"].(string)
	if userID == "" {
		userID = "eval-user"
		payload["user_id"] = userID
	}
	convID, _ := payload["conversation_id"].(string)
	if convID == "" {
		convID = "conv_" + common.GenerateID()
		payload["conversation_id"] = convID
	}
	if _, ok := payload["workflow_mode"]; !ok {
		payload["workflow_mode"] = "auto"
	}
	b.ensureConversation(ctx, convID, userID)

	encoded, _ := json.Marshal(payload)
	req := httptest.NewRequest(http.MethodPost, "/internal/workflow-sessions:start", bytes.NewReader(encoded))
	req = req.WithContext(ctx)
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-User-Id", userID)
	rec := httptest.NewRecorder()
	workflow.StartWorkflowSession(rec, req)
	return map[string]any{
		"status_code": rec.Code,
		"body":        decodeHTTPJSON(rec.Body.Bytes()),
	}, "", nil
}

func (b *coreBridge) getProjection(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		SessionID string `json:"session_id"`
		UserID    string `json:"user_id"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.UserID == "" {
		p.UserID = "eval-user"
	}
	req := httptest.NewRequest(http.MethodGet, "/workflow-sessions/"+p.SessionID+"/projection", nil)
	req = req.WithContext(ctx)
	req = mux.SetURLVars(req, map[string]string{"session_id": p.SessionID})
	req.Header.Set("X-User-Id", p.UserID)
	rec := httptest.NewRecorder()
	workflow.GetSessionProjection(rec, req)
	return map[string]any{
		"status_code": rec.Code,
		"body":        decodeHTTPJSON(rec.Body.Bytes()),
	}, "", nil
}

func (b *coreBridge) transition(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		SessionID string         `json:"session_id"`
		UserID    string         `json:"user_id"`
		Request   map[string]any `json:"request"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.UserID == "" {
		p.UserID = "eval-user"
	}
	if p.Request == nil {
		p.Request = map[string]any{}
	}
	if _, ok := p.Request["user_id"]; !ok {
		p.Request["user_id"] = p.UserID
	}
	if _, ok := p.Request["workflow_mode"]; !ok {
		p.Request["workflow_mode"] = "auto"
	}
	encoded, _ := json.Marshal(p.Request)
	req := httptest.NewRequest(http.MethodPost, "/internal/workflow-sessions/"+p.SessionID+":transition", bytes.NewReader(encoded))
	req = req.WithContext(ctx)
	req = mux.SetURLVars(req, map[string]string{"session_id": p.SessionID})
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-User-Id", p.UserID)
	rec := httptest.NewRecorder()
	workflow.TransitionWorkflowSession(rec, req)
	if rec.Code == http.StatusOK {
		// Upstream workaround (LazyMind recovery_inputs.go:67 omits "sha256:" prefix on recovery input_resources,
		// while executor/paper.go:68 validates "sha256:<hex>"). Preserve exact SHA-256 verification without editing upstream repo.
		for _, model := range []any{&orm.WorkflowInputResource{}, &orm.WorkflowInputBinding{}, &orm.WorkflowAttemptInputBinding{}} {
			_ = b.db.WithContext(ctx).Model(model).
				Where("content_hash != '' AND content_hash NOT LIKE 'sha256:%'").
				Update("content_hash", gorm.Expr("'sha256:' || content_hash")).Error
		}
	}
	return map[string]any{
		"status_code": rec.Code,
		"body":        decodeHTTPJSON(rec.Body.Bytes()),
	}, "", nil
}

func (b *coreBridge) claimAttempt(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		SessionID  string `json:"session_id"`
		TaskID     string `json:"task_id"`
		AttemptID  string `json:"attempt_id"`
		ExecutorID string `json:"executor_id"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.ExecutorID == "" {
		p.ExecutorID = "eval-subagent-worker"
	}
	var row orm.WorkflowSessionStep
	q := b.db.WithContext(ctx).Model(&orm.WorkflowSessionStep{}).Where("validity = ?", "effective")
	switch {
	case p.AttemptID != "":
		q = q.Where("id = ?", p.AttemptID)
	case p.TaskID != "":
		q = q.Where("task_id = ?", p.TaskID)
	case p.SessionID != "":
		q = q.Where("session_id = ? AND status = ?", p.SessionID, "queued").Order("created_at ASC")
	default:
		return nil, "INVALID_PARAMS", errors.New("attempt_id, task_id, or session_id is required")
	}
	if err := q.First(&row).Error; err != nil {
		return nil, "ATTEMPT_NOT_FOUND", err
	}
	claim, err := b.attemptService.ClaimAttemptForHost(ctx, row.ID, p.ExecutorID, "")
	if err != nil {
		return nil, "CLAIM_FAILED", err
	}
	attemptCtx, err := b.remoteHandler.Contexts.LoadAttemptContext(ctx, row.ID)
	if err != nil {
		return nil, "CONTEXT_LOAD_FAILED", err
	}
	return map[string]any{
		"attempt_id":         row.ID,
		"task_id":            row.TaskID,
		"session_id":         row.SessionID,
		"step_id":            row.StepID,
		"attempt_no":         row.Attempt,
		"lease_token":        claim.LeaseToken,
		"fencing_generation": claim.FencingGeneration,
		"context":            attemptCtx,
	}, "", nil
}

func enrichManagedFile(val any) any {
	m, ok := val.(map[string]any)
	if !ok {
		return val
	}
	// Unwrap {"value": ..., "source": "external"} snapshots if present
	if src, ok := m["source"].(string); ok && src == "external" {
		if inner, has := m["value"]; has {
			return enrichManagedFile(inner)
		}
	}
	if storage, _ := m["storage"].(string); storage == "managed_file" {
		if p, _ := m["path"].(string); p != "" {
			ext := strings.ToLower(filepath.Ext(p))
			if ext == ".md" || ext == ".txt" || ext == ".json" || ext == ".html" || ext == ".yml" || ext == ".yaml" || ext == ".csv" || ext == ".lmd" {
				if raw, err := os.ReadFile(p); err == nil && len(raw) <= 256*1024 {
					cloned := make(map[string]any, len(m)+1)
					for k, v := range m {
						cloned[k] = v
					}
					cloned["text_content"] = string(raw)
					return cloned
				}
			}
		}
	}
	return val
}

func decodeRevisionValue(ctx context.Context, db *gorm.DB, rev orm.WorkflowSlotRevision) any {
	raw, err := publication.Bytes(db.WithContext(ctx), rev)
	if err == nil && len(raw) > 0 {
		var parsed any
		if json.Unmarshal(raw, &parsed) == nil {
			if m, ok := parsed.(map[string]any); ok {
				if text, ok := m["text"].(string); ok && len(m) == 1 {
					return text
				}
				if text, ok := m["text"].(string); ok && len(m) == 2 {
					if _, hasIdx := m["list_index"]; hasIdx {
						return text
					}
				}
			}
			return enrichManagedFile(parsed)
		}
		return string(raw)
	}
	if len(rev.ContentSnapshot) > 0 {
		var parsed any
		if json.Unmarshal(rev.ContentSnapshot, &parsed) == nil {
			return enrichManagedFile(parsed)
		}
		return string(rev.ContentSnapshot)
	}
	return nil
}

func (b *coreBridge) readAttemptInputs(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		AttemptID string `json:"attempt_id"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	var step orm.WorkflowSessionStep
	if err := b.db.WithContext(ctx).Where("id = ?", p.AttemptID).First(&step).Error; err != nil {
		return nil, "ATTEMPT_NOT_FOUND", err
	}
	var bindings []orm.WorkflowAttemptInputBinding
	if err := b.db.WithContext(ctx).Where("attempt_id = ?", p.AttemptID).Order("created_at ASC").Find(&bindings).Error; err != nil {
		return nil, "INPUT_BINDING_QUERY_FAILED", err
	}
	inputs := map[string]any{}
	listItems := map[string][]map[string]any{}
	witnesses := make([]map[string]any, 0, len(bindings))
	for _, bind := range bindings {
		var rev orm.WorkflowSlotRevision
		if err := b.db.WithContext(ctx).Where("id = ?", bind.MaterialRevisionID).First(&rev).Error; err == nil {
			val := decodeRevisionValue(ctx, b.db.DB, rev)
			if rev.ListIndex != nil {
				listItems[bind.MaterialID] = append(listItems[bind.MaterialID], map[string]any{
					"list_index":  *rev.ListIndex,
					"revision":    rev.Revision,
					"artifact_id": rev.ID,
					"value":       val,
				})
			} else {
				inputs[bind.MaterialID] = val
			}
			w := map[string]any{
				"material_id": bind.MaterialID,
				"revision_id": rev.ID,
				"revision":    rev.Revision,
				"source_type": "artifact",
				"validity":    rev.Validity,
			}
			if rev.ListIndex != nil {
				w["list_index"] = *rev.ListIndex
			}
			witnesses = append(witnesses, w)
			continue
		}
		var inputBind orm.WorkflowInputBinding
		if err := b.db.WithContext(ctx).Where("id = ?", bind.MaterialRevisionID).First(&inputBind).Error; err == nil {
			var res orm.WorkflowInputResource
			if err := b.db.WithContext(ctx).Where("id = ?", inputBind.ResourceID).First(&res).Error; err == nil {
				var parsed any
				if json.Unmarshal(res.Content, &parsed) == nil {
					inputs[bind.MaterialID] = enrichManagedFile(parsed)
				} else {
					inputs[bind.MaterialID] = string(res.Content)
				}
				witnesses = append(witnesses, map[string]any{
					"material_id": bind.MaterialID,
					"revision_id": inputBind.ID,
					"resource_id": res.ID,
					"source_type": "input_resource",
					"validity":    inputBind.Validity,
				})
			}
		}
	}
	for matID, items := range listItems {
		sort.Slice(items, func(i, j int) bool {
			return items[i]["list_index"].(int) < items[j]["list_index"].(int)
		})
		inputs[matID] = items
	}
	// Also surface effective session-level external/recovery input bindings (e.g. from snapshotRecoveryInputs)
	var extBindings []orm.WorkflowInputBinding
	if err := b.db.WithContext(ctx).Where("workflow_session_id = ? AND validity = ?", step.SessionID, "effective").Find(&extBindings).Error; err == nil {
		for _, eb := range extBindings {
			if _, exists := inputs[eb.MaterialID]; exists {
				continue
			}
			var res orm.WorkflowInputResource
			if err := b.db.WithContext(ctx).Where("id = ?", eb.ResourceID).First(&res).Error; err == nil {
				var parsed any
				if json.Unmarshal(res.Content, &parsed) == nil {
					inputs[eb.MaterialID] = enrichManagedFile(parsed)
				} else {
					inputs[eb.MaterialID] = string(res.Content)
				}
				witnesses = append(witnesses, map[string]any{
					"material_id": eb.MaterialID,
					"revision_id": eb.ID,
					"resource_id": res.ID,
					"source_type": "recovery_input",
					"validity":    eb.Validity,
				})
			}
		}
	}
	return map[string]any{
		"attempt_id": p.AttemptID,
		"step_id":    step.StepID,
		"inputs":     inputs,
		"witnesses":  witnesses,
	}, "", nil
}

func (b *coreBridge) saveArtifact(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		AttemptID   string          `json:"attempt_id"`
		LeaseToken  string          `json:"lease_token"`
		Slot        string          `json:"slot"`
		Seq         int             `json:"seq"`
		ContentType string          `json:"content_type"`
		Value       json.RawMessage `json:"value"`
		Caption     string          `json:"caption"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.Seq < 1 {
		p.Seq = 1
	}
	art := executor.Artifact{
		Slot:        p.Slot,
		Seq:         p.Seq,
		ContentType: p.ContentType,
		Value:       p.Value,
	}
	encoded, _ := json.Marshal(art)
	req := httptest.NewRequest(http.MethodPost, "/internal/workflow-attempts/"+p.AttemptID+"/artifacts", bytes.NewReader(encoded))
	req = req.WithContext(ctx)
	req = mux.SetURLVars(req, map[string]string{"attempt_id": p.AttemptID})
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Workflow-Lease-Token", p.LeaseToken)
	attachRemoteAuth(req)
	rec := httptest.NewRecorder()
	b.remoteHandler.SaveArtifact(rec, req)
	return map[string]any{
		"status_code": rec.Code,
		"body":        decodeHTTPJSON(rec.Body.Bytes()),
	}, "", nil
}

func (b *coreBridge) completeAttempt(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		AttemptID  string          `json:"attempt_id"`
		LeaseToken string          `json:"lease_token"`
		Result     json.RawMessage `json:"result"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if len(p.Result) == 0 {
		p.Result = json.RawMessage(`{}`)
	}
	body, _ := json.Marshal(map[string]any{
		"lease_token": p.LeaseToken,
		"result":      p.Result,
	})
	req := httptest.NewRequest(http.MethodPost, "/internal/workflow-attempts/"+p.AttemptID+":complete", bytes.NewReader(body))
	req = req.WithContext(ctx)
	req = mux.SetURLVars(req, map[string]string{"attempt_id": p.AttemptID})
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Workflow-Lease-Token", p.LeaseToken)
	attachRemoteAuth(req)
	rec := httptest.NewRecorder()
	b.remoteHandler.Complete(rec, req)
	resp := map[string]any{
		"status_code": rec.Code,
		"body":        decodeHTTPJSON(rec.Body.Bytes()),
	}
	if rec.Code == http.StatusOK {
		var row orm.WorkflowSessionStep
		if err := b.db.WithContext(ctx).Where("id = ?", p.AttemptID).First(&row).Error; err == nil {
			if finErr := workflow.FinalizeHostAttempt(ctx, b.db.DB, row.SessionID, row.StepID, row.ID, "succeeded"); finErr != nil {
				return resp, "FINALIZE_FAILED", finErr
			}
		}
	}
	return resp, "", nil
}

func (b *coreBridge) failAttempt(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		AttemptID  string          `json:"attempt_id"`
		LeaseToken string          `json:"lease_token"`
		ErrorCode  string          `json:"error_code"`
		Result     json.RawMessage `json:"result"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.ErrorCode == "" {
		p.ErrorCode = "SUBAGENT_FAILED"
	}
	if len(p.Result) == 0 {
		p.Result = json.RawMessage(`{}`)
	}
	body, _ := json.Marshal(map[string]any{
		"lease_token": p.LeaseToken,
		"error_code":  p.ErrorCode,
		"result":      p.Result,
	})
	req := httptest.NewRequest(http.MethodPost, "/internal/workflow-attempts/"+p.AttemptID+":fail", bytes.NewReader(body))
	req = req.WithContext(ctx)
	req = mux.SetURLVars(req, map[string]string{"attempt_id": p.AttemptID})
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("X-Workflow-Lease-Token", p.LeaseToken)
	attachRemoteAuth(req)
	rec := httptest.NewRecorder()
	b.remoteHandler.Fail(rec, req)
	resp := map[string]any{
		"status_code": rec.Code,
		"body":        decodeHTTPJSON(rec.Body.Bytes()),
	}
	if rec.Code == http.StatusOK {
		var row orm.WorkflowSessionStep
		if err := b.db.WithContext(ctx).Where("id = ?", p.AttemptID).First(&row).Error; err == nil {
			if finErr := workflow.FinalizeHostAttempt(ctx, b.db.DB, row.SessionID, row.StepID, row.ID, "failed"); finErr != nil {
				return resp, "FINALIZE_FAILED", finErr
			}
		}
	}
	return resp, "", nil
}

func (b *coreBridge) patchArtifact(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		Owner            string          `json:"owner"`
		ArtifactID       string          `json:"artifact_id"`
		BaseRevision     int             `json:"base_revision"`
		ContentType      string          `json:"content_type"`
		Value            json.RawMessage `json:"value"`
		Caption          *string         `json:"caption"`
		CommandID        string          `json:"command_id"`
		SkipInvalidation bool            `json:"skip_invalidation"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.Owner == "" {
		p.Owner = "eval-user"
	}
	if p.CommandID == "" {
		p.CommandID = "patch_" + common.GenerateID()
	}
	if p.ContentType == "" {
		p.ContentType = "text"
	}
	if !p.SkipInvalidation {
		art, err := b.repo.PatchArtifact(ctx, p.Owner, p.ArtifactID, p.BaseRevision, p.ContentType, p.Value, p.Caption, p.CommandID)
		if err != nil {
			return nil, "PATCH_FAILED", err
		}
		return art, "", nil
	}
	// LM-NoInv ablation path ONLY: identical slot revision update WITHOUT artifactgraph.InvalidateConsumers.
	val := common.CanonicalizeTextArtifactValue(p.ContentType, p.Value)
	current, err := b.repo.ReadArtifact(ctx, p.Owner, p.ArtifactID)
	if err != nil {
		return nil, "PATCH_FAILED", err
	}
	now := time.Now().UTC()
	humanID, revID := common.GenerateID(), common.GenerateID()
	var created orm.WorkflowSlotRevision
	err = b.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		session, lerr := artifactgraph.LockSession(tx, current.SessionID)
		if lerr != nil {
			return lerr
		}
		q := tx.Model(&orm.WorkflowSlotRevision{}).Where("session_id = ? AND slot_id = ? AND selected = ?", current.SessionID, current.SlotID, true)
		if current.ListIndex == nil {
			q = q.Where("list_index IS NULL")
		} else {
			q = q.Where("list_index = ?", *current.ListIndex)
		}
		if uerr := q.Where("revision = ? AND validity = ?", p.BaseRevision, "effective").Update("selected", false).Error; uerr != nil {
			return uerr
		}
		if cerr := tx.Create(&orm.WorkflowHumanArtifact{
			ID: humanID, SessionID: current.SessionID, Slot: current.Slot,
			ContentType: p.ContentType, Value: val, Caption: p.Caption, CreatedAt: now,
		}).Error; cerr != nil {
			return cerr
		}
		var maxRev int
		_ = tx.Model(&orm.WorkflowSlotRevision{}).Select("COALESCE(MAX(revision), 0)").
			Where("session_id = ? AND slot_id = ?", current.SessionID, current.SlotID).Scan(&maxRev).Error
		created = orm.WorkflowSlotRevision{
			ID: revID, SessionID: current.SessionID, SlotID: current.SlotID,
			Revision: maxRev + 1, ListIndex: current.ListIndex, Selected: true,
			HumanArtifactID: &humanID, ChangeSource: "agent", ProducerAttemptID: current.ProducerAttemptID,
			Slot: current.Slot, StepID: current.StepID, Attempt: current.Attempt,
			Validity: "effective", CreatedAt: now,
		}
		if cerr := tx.Create(&created).Error; cerr != nil {
			return cerr
		}
		stateVersion := session.StateVersion + 1
		if uerr := tx.Model(session).Updates(map[string]any{"state_version": stateVersion, "updated_at": now}).Error; uerr != nil {
			return uerr
		}
		return controlstore.RefreshReviews(tx, session)
	})
	if err != nil {
		return nil, "PATCH_FAILED", err
	}
	art, err := b.repo.ReadArtifact(ctx, p.Owner, created.ID)
	if err != nil {
		return nil, "PATCH_FAILED", err
	}
	return art, "", nil
}

func (b *coreBridge) deleteArtifact(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		Owner            string `json:"owner"`
		ArtifactID       string `json:"artifact_id"`
		BaseRevision     int    `json:"base_revision"`
		CommandID        string `json:"command_id"`
		SkipInvalidation bool   `json:"skip_invalidation"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.Owner == "" {
		p.Owner = "eval-user"
	}
	if p.CommandID == "" {
		p.CommandID = "del_" + common.GenerateID()
	}
	if !p.SkipInvalidation {
		art, err := b.repo.DeleteArtifact(ctx, p.Owner, p.ArtifactID, p.BaseRevision, p.CommandID)
		if err != nil {
			return nil, "DELETE_FAILED", err
		}
		return art, "", nil
	}
	// LM-NoInv ablation path ONLY: identical tombstone deletion WITHOUT artifactgraph.InvalidateConsumers.
	current, err := b.repo.ReadArtifact(ctx, p.Owner, p.ArtifactID)
	if err != nil {
		return nil, "DELETE_FAILED", err
	}
	now := time.Now().UTC()
	humanID, revID := common.GenerateID(), common.GenerateID()
	var created orm.WorkflowSlotRevision
	err = b.db.WithContext(ctx).Transaction(func(tx *gorm.DB) error {
		session, lerr := artifactgraph.LockSession(tx, current.SessionID)
		if lerr != nil {
			return lerr
		}
		q := tx.Model(&orm.WorkflowSlotRevision{}).Where("session_id = ? AND slot_id = ? AND selected = ?", current.SessionID, current.SlotID, true)
		if current.ListIndex == nil {
			q = q.Where("list_index IS NULL")
		} else {
			q = q.Where("list_index = ?", *current.ListIndex)
		}
		if uerr := q.Where("revision = ?", p.BaseRevision).Update("selected", false).Error; uerr != nil {
			return uerr
		}
		caption := "deleted"
		if cerr := tx.Create(&orm.WorkflowHumanArtifact{
			ID: humanID, SessionID: current.SessionID, Slot: current.Slot,
			ContentType: "application/x-lazymind-deleted", Value: json.RawMessage(`null`),
			Caption: &caption, CreatedAt: now,
		}).Error; cerr != nil {
			return cerr
		}
		var maxRev int
		_ = tx.Model(&orm.WorkflowSlotRevision{}).Select("COALESCE(MAX(revision), 0)").
			Where("session_id = ? AND slot_id = ?", current.SessionID, current.SlotID).Scan(&maxRev).Error
		created = orm.WorkflowSlotRevision{
			ID: revID, SessionID: current.SessionID, SlotID: current.SlotID,
			Revision: maxRev + 1, ListIndex: current.ListIndex, Selected: true,
			HumanArtifactID: &humanID, ChangeSource: "agent", ProducerAttemptID: current.ProducerAttemptID,
			Slot: current.Slot, StepID: current.StepID, Attempt: current.Attempt,
			Validity: "deleted", CreatedAt: now,
		}
		if cerr := tx.Create(&created).Error; cerr != nil {
			return cerr
		}
		stateVersion := session.StateVersion + 1
		if uerr := tx.Model(session).Updates(map[string]any{"state_version": stateVersion, "updated_at": now}).Error; uerr != nil {
			return uerr
		}
		return controlstore.RefreshReviews(tx, session)
	})
	if err != nil {
		return nil, "DELETE_FAILED", err
	}
	art, err := b.repo.ReadArtifact(ctx, p.Owner, created.ID)
	if err != nil {
		return nil, "DELETE_FAILED", err
	}
	return art, "", nil
}

func (b *coreBridge) rollbackSlot(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		SessionID      string `json:"session_id"`
		SlotID         string `json:"slot_id"`
		ListIndex      *int   `json:"list_index"`
		TargetRevision int    `json:"target_revision"`
		UserID         string `json:"user_id"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.UserID == "" {
		p.UserID = "eval-user"
	}
	rev, err := workflow.RollbackSlotRevision(ctx, b.db.DB, p.SessionID, p.SlotID, p.ListIndex, p.TargetRevision, p.UserID)
	if err != nil {
		return nil, "ROLLBACK_FAILED", err
	}
	return rev, "", nil
}

func (b *coreBridge) confirmReview(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		SessionID            string `json:"session_id"`
		StepID               string `json:"step_id"`
		ExpectedStateVersion int64  `json:"expected_state_version"`
		Owner                string `json:"owner"`
		ConversationID       string `json:"conversation_id"`
		PreferenceScope      string `json:"preference_scope"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.Owner == "" {
		p.Owner = "eval-user"
	}
	if p.ConversationID == "" {
		var sess orm.WorkflowSession
		if err := b.db.WithContext(ctx).Where("id = ?", p.SessionID).First(&sess).Error; err != nil {
			return nil, "SESSION_NOT_FOUND", err
		}
		p.ConversationID = sess.ConversationID
		if p.ExpectedStateVersion == 0 {
			p.ExpectedStateVersion = sess.StateVersion
		}
	}
	version, err := workflow.BeginNativeControlTurn(ctx, b.db.DB, p.Owner, p.ConversationID, workflow.NativeControlCommand{
		SessionID:            p.SessionID,
		Kind:                 "approve",
		StepID:               p.StepID,
		ExpectedStateVersion: p.ExpectedStateVersion,
		PreferenceScope:      p.PreferenceScope,
	})
	if err != nil {
		return nil, "APPROVE_FAILED", err
	}
	return map[string]any{"approved": true, "step_id": p.StepID, "state_version": version}, "", nil
}

func (b *coreBridge) continueWorkflow(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		SessionID            string `json:"session_id"`
		ExpectedStateVersion int64  `json:"expected_state_version"`
		Owner                string `json:"owner"`
		ConversationID       string `json:"conversation_id"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	if p.Owner == "" {
		p.Owner = "eval-user"
	}
	var sess orm.WorkflowSession
	if err := b.db.WithContext(ctx).Where("id = ?", p.SessionID).First(&sess).Error; err != nil {
		return nil, "SESSION_NOT_FOUND", err
	}
	if p.ConversationID == "" {
		p.ConversationID = sess.ConversationID
	}
	if p.ExpectedStateVersion == 0 {
		p.ExpectedStateVersion = sess.StateVersion
	}
	version, err := workflow.BeginNativeControlTurn(ctx, b.db.DB, p.Owner, p.ConversationID, workflow.NativeControlCommand{
		SessionID:            p.SessionID,
		Kind:                 "continue",
		HistoryID:            "cont_" + common.GenerateID(),
		ExpectedStateVersion: p.ExpectedStateVersion,
	})
	if err != nil {
		return nil, "CONTINUE_FAILED", err
	}
	return map[string]any{"continued": true, "state_version": version}, "", nil
}

func (b *coreBridge) listArtifacts(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		SessionID  string `json:"session_id"`
		IncludeAll bool   `json:"include_all"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	q := b.db.WithContext(ctx).Where("session_id = ?", p.SessionID)
	if !p.IncludeAll {
		q = q.Where("selected = ?", true)
	}
	var rows []orm.WorkflowSlotRevision
	if err := q.Order("slot_id ASC, revision ASC").Find(&rows).Error; err != nil {
		return nil, "LIST_FAILED", err
	}
	out := make([]map[string]any, 0, len(rows))
	for _, r := range rows {
		out = append(out, map[string]any{
			"artifact_id":         r.ID,
			"slot_id":             r.SlotID,
			"slot":                r.Slot,
			"revision":            r.Revision,
			"list_index":          r.ListIndex,
			"selected":            r.Selected,
			"validity":            r.Validity,
			"change_source":       r.ChangeSource,
			"step_id":             r.StepID,
			"attempt":             r.Attempt,
			"producer_attempt_id": r.ProducerAttemptID,
			"content":             decodeRevisionValue(ctx, b.db.DB, r),
			"created_at":          r.CreatedAt,
		})
	}
	return map[string]any{"artifacts": out}, "", nil
}

func (b *coreBridge) dumpAudit(ctx context.Context, raw json.RawMessage) (any, string, error) {
	var p struct {
		SessionID string `json:"session_id"`
	}
	if err := json.Unmarshal(raw, &p); err != nil {
		return nil, "INVALID_PARAMS", err
	}
	var session orm.WorkflowSession
	_ = b.db.WithContext(ctx).Where("id = ?", p.SessionID).First(&session).Error
	var steps []orm.WorkflowSessionStep
	_ = b.db.WithContext(ctx).Where("session_id = ?", p.SessionID).Order("created_at ASC, attempt ASC").Find(&steps).Error
	var revisions []orm.WorkflowSlotRevision
	_ = b.db.WithContext(ctx).Where("session_id = ?", p.SessionID).Order("created_at ASC, revision ASC").Find(&revisions).Error
	var attemptInputs []orm.WorkflowAttemptInputBinding
	_ = b.db.WithContext(ctx).Where("session_id = ?", p.SessionID).Order("created_at ASC").Find(&attemptInputs).Error
	var inputBindings []orm.WorkflowInputBinding
	_ = b.db.WithContext(ctx).Where("workflow_session_id = ?", p.SessionID).Order("created_at ASC").Find(&inputBindings).Error
	var routes []orm.WorkflowRouteDecision
	_ = b.db.WithContext(ctx).Where("session_id = ?", p.SessionID).Order("created_at ASC").Find(&routes).Error
	var commands []orm.WorkflowTransitionCommand
	_ = b.db.WithContext(ctx).Where("session_id = ? OR session_id = ''", p.SessionID).Order("created_at ASC").Find(&commands).Error
	var events []orm.WorkflowEvent
	_ = b.db.WithContext(ctx).Where("session_id = ?", p.SessionID).Order("id ASC").Find(&events).Error

	return map[string]any{
		"session":                session,
		"attempts":               steps,
		"slot_revisions":         revisions,
		"attempt_input_bindings": attemptInputs,
		"input_bindings":         inputBindings,
		"route_decisions":        routes,
		"transition_commands":    commands,
		"events":                 events,
	}, "", nil
}

func (b *coreBridge) handle(ctx context.Context, req rpcRequest) rpcResponse {
	start := time.Now()
	var (
		res  any
		code string
		err  error
	)
	switch req.Method {
	case "ping":
		res = map[string]any{"pong": true}
	case "publish_workflow":
		res, code, err = b.publishWorkflow(ctx, req.Params)
	case "start_session":
		res, code, err = b.startSession(ctx, req.Params)
	case "get_projection":
		res, code, err = b.getProjection(ctx, req.Params)
	case "transition":
		res, code, err = b.transition(ctx, req.Params)
	case "claim_attempt":
		res, code, err = b.claimAttempt(ctx, req.Params)
	case "read_attempt_inputs":
		res, code, err = b.readAttemptInputs(ctx, req.Params)
	case "save_artifact":
		res, code, err = b.saveArtifact(ctx, req.Params)
	case "complete_attempt":
		res, code, err = b.completeAttempt(ctx, req.Params)
	case "fail_attempt":
		res, code, err = b.failAttempt(ctx, req.Params)
	case "patch_artifact":
		res, code, err = b.patchArtifact(ctx, req.Params)
	case "delete_artifact":
		res, code, err = b.deleteArtifact(ctx, req.Params)
	case "rollback_slot":
		res, code, err = b.rollbackSlot(ctx, req.Params)
	case "list_artifacts":
		res, code, err = b.listArtifacts(ctx, req.Params)
	case "dump_audit":
		res, code, err = b.dumpAudit(ctx, req.Params)
	case "confirm_review":
		res, code, err = b.confirmReview(ctx, req.Params)
	case "continue_workflow":
		res, code, err = b.continueWorkflow(ctx, req.Params)
	default:
		code = "UNKNOWN_METHOD"
		err = fmt.Errorf("unknown method: %s", req.Method)
	}
	latency := time.Since(start).Microseconds()
	if err != nil {
		return rpcResponse{
			ID:        req.ID,
			OK:        false,
			Result:    res,
			Error:     err.Error(),
			ErrorCode: code,
			LatencyUS: latency,
		}
	}
	return rpcResponse{
		ID:        req.ID,
		OK:        true,
		Result:    res,
		LatencyUS: latency,
	}
}

const fixtureServiceHost = "evalcore.invalid"

type fixtureServiceTransport struct{}

func (fixtureServiceTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	if r.Body != nil {
		defer r.Body.Close()
	}
	if r.URL.Host != fixtureServiceHost {
		return nil, fmt.Errorf("evalcore external network disabled: %s", r.URL.Host)
	}
	rec := httptest.NewRecorder()
	serveFixtureService(rec, r)
	return rec.Result(), nil
}

func serveFixtureService(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	if r.URL.Path == "/api/workflow/paper/verify" {
		var payload struct {
			Context   map[string]any   `json:"context"`
			Artifacts []map[string]any `json:"artifacts"`
		}
		if err := json.NewDecoder(r.Body).Decode(&payload); err != nil {
			w.WriteHeader(http.StatusUnprocessableEntity)
			_, _ = w.Write([]byte(`{"valid":false}`))
			return
		}
		stepID, _ := payload.Context["step_id"].(string)
		seen := map[string]bool{}
		for _, art := range payload.Artifacts {
			slot, _ := art["slot"].(string)
			if slot != "" && art["value"] != nil {
				seen[slot] = true
			}
		}
		valid := len(payload.Artifacts) > 0 && (stepID == "" || seen[stepID+"_receipt"])
		if valid {
			_, _ = w.Write([]byte(`{"valid":true}`))
		} else {
			_, _ = w.Write([]byte(`{"valid":false}`))
		}
		return
	}
	switch r.URL.Path {
	case "/api/authservice/v1/cloud/connections/internal/chat-enabled":
		_, _ = w.Write([]byte(`{"code":0,"data":{"items":[]}}`))
	default:
		w.WriteHeader(http.StatusNotFound)
	}
}

func main() {
	dbPath := flag.String("db", ":memory:", "SQLite database path or :memory:")
	uploadRoot := flag.String("upload-root", "", "Isolated LAZYMIND_UPLOAD_ROOT directory for managed file/image artifacts")
	flag.Parse()

	if strings.TrimSpace(*uploadRoot) != "" {
		_ = os.MkdirAll(*uploadRoot, 0o755)
		_ = os.Setenv("LAZYMIND_UPLOAD_ROOT", *uploadRoot)
	} else if *dbPath != "" && *dbPath != ":memory:" {
		dir := filepath.Join(filepath.Dir(*dbPath), "core_uploads")
		_ = os.MkdirAll(dir, 0o755)
		_ = os.Setenv("LAZYMIND_UPLOAD_ROOT", dir)
	} else {
		if dir, err := os.MkdirTemp("", "evalcore-uploads-*"); err == nil {
			defer os.RemoveAll(dir)
			_ = os.Setenv("LAZYMIND_UPLOAD_ROOT", dir)
		}
	}

	// Feed the Core fixture responses in-process, even in a checkout configured for a live instance.
	http.DefaultTransport = fixtureServiceTransport{}
	serviceURL := "http://" + fixtureServiceHost
	_ = os.Setenv("LAZYMIND_AUTH_SERVICE_URL", serviceURL+"/api/authservice")
	_ = os.Setenv("LAZYMIND_SCAN_CONTROL_PLANE_URL", serviceURL)
	_ = os.Setenv("LAZYMIND_CHAT_SERVICE_URL", serviceURL)

	// Route any fmt.Printf logs from lazymind/core to stderr so stdout carries pure JSON-RPC lines.
	rpcOut := os.Stdout
	os.Stdout = os.Stderr

	dsn := *dbPath
	if dsn == ":memory:" {
		dsn = "file:evalcore_mem?mode=memory&cache=shared"
	}
	db, err := openCoreDB(dsn)
	if err != nil {
		fmt.Fprintf(os.Stderr, "evalcore init failed: %v\n", err)
		os.Exit(1)
	}
	bridge := newCoreBridge(db)
	reader := bufio.NewReaderSize(os.Stdin, 16<<20)
	writer := bufio.NewWriterSize(rpcOut, 1<<20)
	ctx := context.Background()

	for {
		line, readErr := reader.ReadBytes('\n')
		if len(bytes.TrimSpace(line)) > 0 {
			var req rpcRequest
			var resp rpcResponse
			if err := json.Unmarshal(line, &req); err != nil {
				resp = rpcResponse{OK: false, Error: err.Error(), ErrorCode: "INVALID_JSON"}
			} else {
				resp = bridge.handle(ctx, req)
			}
			encoded, _ := json.Marshal(resp)
			_, _ = writer.Write(encoded)
			_ = writer.WriteByte('\n')
			_ = writer.Flush()
		}
		if readErr != nil {
			if errors.Is(readErr, io.EOF) {
				break
			}
			fmt.Fprintf(os.Stderr, "evalcore read error: %v\n", readErr)
			os.Exit(1)
		}
	}
}
