# 数据结构

> 自动生成：字段必填性、默认值、枚举与约束以以下 JSON Schema 为准。

用户和管理服务各有独立模型。`$ref` 指向同一 OpenAPI 文件的 `components/schemas`；管理模型名称的下划线是源码中的名称。

## 用户服务

### ArtifactView

```json
{
  "properties": {
    "download_url": {
      "title": "Download Url",
      "type": "string"
    },
    "id": {
      "title": "Id",
      "type": "string"
    },
    "kind": {
      "title": "Kind",
      "type": "string"
    },
    "name": {
      "title": "Name",
      "type": "string"
    },
    "size": {
      "title": "Size",
      "type": "integer"
    }
  },
  "required": [
    "id",
    "name",
    "kind",
    "size",
    "download_url"
  ],
  "title": "ArtifactView",
  "type": "object"
}
```

### AuthInput

```json
{
  "properties": {
    "password": {
      "maxLength": 256,
      "minLength": 4,
      "title": "Password",
      "type": "string"
    },
    "username": {
      "maxLength": 80,
      "minLength": 3,
      "title": "Username",
      "type": "string"
    }
  },
  "required": [
    "username",
    "password"
  ],
  "title": "AuthInput",
  "type": "object"
}
```

### ClientResourceGenerate

```json
{
  "properties": {
    "description": {
      "minLength": 1,
      "title": "Description",
      "type": "string"
    },
    "name": {
      "minLength": 1,
      "title": "Name",
      "type": "string"
    }
  },
  "required": [
    "name",
    "description"
  ],
  "title": "ClientResourceGenerate",
  "type": "object"
}
```

### ClientResourceUpdate

```json
{
  "properties": {
    "content": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Content"
    },
    "mounted": {
      "anyOf": [
        {
          "type": "boolean"
        },
        {
          "type": "null"
        }
      ],
      "title": "Mounted"
    }
  },
  "title": "ClientResourceUpdate",
  "type": "object"
}
```

### ClientResourceView

```json
{
  "properties": {
    "builtin": {
      "title": "Builtin",
      "type": "boolean"
    },
    "content": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Content"
    },
    "files": {
      "items": {
        "additionalProperties": true,
        "type": "object"
      },
      "title": "Files",
      "type": "array"
    },
    "kind": {
      "const": "skills",
      "title": "Kind",
      "type": "string"
    },
    "mounted": {
      "title": "Mounted",
      "type": "boolean"
    },
    "name": {
      "title": "Name",
      "type": "string"
    }
  },
  "required": [
    "kind",
    "name",
    "mounted",
    "builtin"
  ],
  "title": "ClientResourceView",
  "type": "object"
}
```

### ContextView

```json
{
  "properties": {
    "before_tokens": {
      "anyOf": [
        {
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Before Tokens"
    },
    "cleared": {
      "default": false,
      "title": "Cleared",
      "type": "boolean"
    },
    "compressed": {
      "default": false,
      "title": "Compressed",
      "type": "boolean"
    },
    "exact": {
      "default": false,
      "title": "Exact",
      "type": "boolean"
    },
    "limit_tokens": {
      "title": "Limit Tokens",
      "type": "integer"
    },
    "message_count": {
      "title": "Message Count",
      "type": "integer"
    },
    "message_tokens": {
      "title": "Message Tokens",
      "type": "integer"
    },
    "percent": {
      "title": "Percent",
      "type": "number"
    },
    "reason": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Reason"
    },
    "tool_tokens": {
      "title": "Tool Tokens",
      "type": "integer"
    },
    "used_tokens": {
      "title": "Used Tokens",
      "type": "integer"
    }
  },
  "required": [
    "used_tokens",
    "message_tokens",
    "tool_tokens",
    "limit_tokens",
    "percent",
    "message_count"
  ],
  "title": "ContextView",
  "type": "object"
}
```

### EventView

```json
{
  "properties": {
    "data": {
      "additionalProperties": true,
      "title": "Data",
      "type": "object"
    },
    "id": {
      "title": "Id",
      "type": "integer"
    },
    "run_id": {
      "title": "Run Id",
      "type": "string"
    },
    "session_id": {
      "title": "Session Id",
      "type": "string"
    },
    "timestamp": {
      "title": "Timestamp",
      "type": "string"
    },
    "type": {
      "title": "Type",
      "type": "string"
    }
  },
  "required": [
    "id",
    "run_id",
    "session_id",
    "type",
    "timestamp",
    "data"
  ],
  "title": "EventView",
  "type": "object"
}
```

### FileView

```json
{
  "properties": {
    "filename": {
      "title": "Filename",
      "type": "string"
    },
    "id": {
      "title": "Id",
      "type": "string"
    },
    "size": {
      "title": "Size",
      "type": "integer"
    }
  },
  "required": [
    "id",
    "filename",
    "size"
  ],
  "title": "FileView",
  "type": "object"
}
```

### HTTPValidationError

```json
{
  "properties": {
    "detail": {
      "items": {
        "$ref": "#/components/schemas/ValidationError"
      },
      "title": "Detail",
      "type": "array"
    }
  },
  "title": "HTTPValidationError",
  "type": "object"
}
```

### MessageView

```json
{
  "properties": {
    "attachments": {
      "items": {
        "type": "string"
      },
      "title": "Attachments",
      "type": "array"
    },
    "content": {
      "title": "Content",
      "type": "string"
    },
    "created_at": {
      "title": "Created At",
      "type": "string"
    },
    "role": {
      "enum": [
        "user",
        "assistant"
      ],
      "title": "Role",
      "type": "string"
    }
  },
  "required": [
    "role",
    "content",
    "created_at"
  ],
  "title": "MessageView",
  "type": "object"
}
```

### ModelPrefsIn

```json
{
  "description": "用户角色级模型偏好；None = 跟随默认（管理员配置的当前模型）。",
  "properties": {
    "main_model_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Main Model Id"
    },
    "sub_model_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Sub Model Id"
    },
    "vision_model_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Vision Model Id"
    }
  },
  "title": "ModelPrefsIn",
  "type": "object"
}
```

### ProxySessionView

```json
{
  "description": "One-shot 代理调用：创建结果（POST /v1/proxy/sessions）。",
  "properties": {
    "files": {
      "items": {
        "type": "string"
      },
      "title": "Files",
      "type": "array"
    },
    "run_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Run Id"
    },
    "session_id": {
      "title": "Session Id",
      "type": "string"
    },
    "skill": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Skill"
    }
  },
  "required": [
    "session_id",
    "run_id"
  ],
  "title": "ProxySessionView",
  "type": "object"
}
```

### ProxyStatusView

```json
{
  "description": "One-shot 代理调用：任务状态（GET /v1/proxy/sessions/{id}）。",
  "properties": {
    "artifacts": {
      "items": {
        "$ref": "#/components/schemas/ArtifactView"
      },
      "title": "Artifacts",
      "type": "array"
    },
    "progress": {
      "default": "",
      "title": "Progress",
      "type": "string"
    },
    "reply": {
      "default": "",
      "title": "Reply",
      "type": "string"
    },
    "result": {
      "anyOf": [
        {
          "additionalProperties": true,
          "type": "object"
        },
        {
          "type": "null"
        }
      ],
      "title": "Result"
    },
    "run_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Run Id"
    },
    "session_id": {
      "title": "Session Id",
      "type": "string"
    },
    "status": {
      "title": "Status",
      "type": "string"
    }
  },
  "required": [
    "session_id",
    "run_id",
    "status"
  ],
  "title": "ProxyStatusView",
  "type": "object"
}
```

### RunCreate

```json
{
  "properties": {
    "attachments": {
      "items": {
        "type": "string"
      },
      "title": "Attachments",
      "type": "array"
    },
    "input": {
      "minLength": 1,
      "title": "Input",
      "type": "string"
    }
  },
  "required": [
    "input"
  ],
  "title": "RunCreate",
  "type": "object"
}
```

### RunView

```json
{
  "properties": {
    "completed_at": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Completed At"
    },
    "created_at": {
      "title": "Created At",
      "type": "string"
    },
    "error": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Error"
    },
    "id": {
      "title": "Id",
      "type": "string"
    },
    "reply": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Reply"
    },
    "session_id": {
      "title": "Session Id",
      "type": "string"
    },
    "status": {
      "enum": [
        "queued",
        "running",
        "cancelling",
        "completed",
        "failed",
        "cancelled"
      ],
      "title": "Status",
      "type": "string"
    }
  },
  "required": [
    "id",
    "session_id",
    "status",
    "created_at"
  ],
  "title": "RunView",
  "type": "object"
}
```

### SessionCreate

```json
{
  "description": "通用基座的 Session 没有领域配置；保留模型以便未来扩展。",
  "properties": {},
  "title": "SessionCreate",
  "type": "object"
}
```

### SessionModelIn

```json
{
  "description": "会话级主模型覆盖；None = 清除覆盖。",
  "properties": {
    "model_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Model Id"
    }
  },
  "title": "SessionModelIn",
  "type": "object"
}
```

### SessionTitlePatch

```json
{
  "properties": {
    "title": {
      "maxLength": 80,
      "minLength": 1,
      "title": "Title",
      "type": "string"
    }
  },
  "required": [
    "title"
  ],
  "title": "SessionTitlePatch",
  "type": "object"
}
```

### SessionView

```json
{
  "properties": {
    "created_at": {
      "title": "Created At",
      "type": "string"
    },
    "id": {
      "title": "Id",
      "type": "string"
    },
    "model_override_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Model Override Id"
    },
    "title": {
      "default": "未命名会话",
      "title": "Title",
      "type": "string"
    }
  },
  "required": [
    "id",
    "created_at"
  ],
  "title": "SessionView",
  "type": "object"
}
```

### TaskCreateInput

```json
{
  "additionalProperties": false,
  "properties": {
    "files": {
      "items": {
        "$ref": "#/components/schemas/TaskFileInput"
      },
      "maxItems": 10,
      "title": "Files",
      "type": "array"
    },
    "prompt": {
      "description": "任务需求文本，可含普通 HTTP/HTTPS 下载链接；文件 base64 和 data URL 必须通过附件字段传输",
      "maxLength": 200000,
      "minLength": 1,
      "title": "Prompt",
      "type": "string"
    }
  },
  "required": [
    "prompt"
  ],
  "title": "TaskCreateInput",
  "type": "object"
}
```

### TaskFileInput

```json
{
  "additionalProperties": false,
  "properties": {
    "content_base64": {
      "description": "原始文件字节的 base64，不含 data URL 头部；不能粘贴进 prompt",
      "maxLength": 28000000,
      "title": "Content Base64",
      "type": "string"
    },
    "name": {
      "description": "附件文件名，不是服务器路径",
      "maxLength": 200,
      "minLength": 1,
      "title": "Name",
      "type": "string"
    }
  },
  "required": [
    "name",
    "content_base64"
  ],
  "title": "TaskFileInput",
  "type": "object"
}
```

### ToolEventView

```json
{
  "properties": {
    "agent": {
      "default": "main",
      "title": "Agent",
      "type": "string"
    },
    "arguments": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Arguments"
    },
    "created_at": {
      "title": "Created At",
      "type": "string"
    },
    "name": {
      "title": "Name",
      "type": "string"
    },
    "result": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Result"
    },
    "run_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Run Id"
    }
  },
  "required": [
    "name",
    "created_at"
  ],
  "title": "ToolEventView",
  "type": "object"
}
```

### UserView

```json
{
  "properties": {
    "avatar_url": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Avatar Url"
    },
    "id": {
      "title": "Id",
      "type": "string"
    },
    "username": {
      "title": "Username",
      "type": "string"
    }
  },
  "required": [
    "id",
    "username"
  ],
  "title": "UserView",
  "type": "object"
}
```

### ValidationError

```json
{
  "properties": {
    "ctx": {
      "title": "Context",
      "type": "object"
    },
    "input": {
      "title": "Input"
    },
    "loc": {
      "items": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "integer"
          }
        ]
      },
      "title": "Location",
      "type": "array"
    },
    "msg": {
      "title": "Message",
      "type": "string"
    },
    "type": {
      "title": "Error Type",
      "type": "string"
    }
  },
  "required": [
    "loc",
    "msg",
    "type"
  ],
  "title": "ValidationError",
  "type": "object"
}
```

### WorkspaceAttachmentCreate

```json
{
  "properties": {
    "path": {
      "minLength": 1,
      "title": "Path",
      "type": "string"
    }
  },
  "required": [
    "path"
  ],
  "title": "WorkspaceAttachmentCreate",
  "type": "object"
}
```

### WorkspaceEntryCreate

```json
{
  "properties": {
    "path": {
      "maxLength": 500,
      "minLength": 1,
      "title": "Path",
      "type": "string"
    },
    "type": {
      "enum": [
        "file",
        "directory"
      ],
      "title": "Type",
      "type": "string"
    }
  },
  "required": [
    "path",
    "type"
  ],
  "title": "WorkspaceEntryCreate",
  "type": "object"
}
```

### WorkspaceExtract

```json
{
  "properties": {
    "path": {
      "maxLength": 500,
      "minLength": 1,
      "title": "Path",
      "type": "string"
    }
  },
  "required": [
    "path"
  ],
  "title": "WorkspaceExtract",
  "type": "object"
}
```

### WorkspaceFileView

```json
{
  "properties": {
    "filename": {
      "title": "Filename",
      "type": "string"
    },
    "path": {
      "title": "Path",
      "type": "string"
    },
    "size": {
      "title": "Size",
      "type": "integer"
    }
  },
  "required": [
    "path",
    "filename",
    "size"
  ],
  "title": "WorkspaceFileView",
  "type": "object"
}
```

### WorkspaceNode

```json
{
  "properties": {
    "children": {
      "items": {
        "$ref": "#/components/schemas/WorkspaceNode"
      },
      "title": "Children",
      "type": "array"
    },
    "name": {
      "title": "Name",
      "type": "string"
    },
    "path": {
      "title": "Path",
      "type": "string"
    },
    "size": {
      "anyOf": [
        {
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Size"
    },
    "truncated": {
      "default": false,
      "title": "Truncated",
      "type": "boolean"
    },
    "type": {
      "enum": [
        "directory",
        "file"
      ],
      "title": "Type",
      "type": "string"
    },
    "virtual": {
      "default": false,
      "title": "Virtual",
      "type": "boolean"
    }
  },
  "required": [
    "name",
    "path",
    "type"
  ],
  "title": "WorkspaceNode",
  "type": "object"
}
```

### WorkspaceTransfer

```json
{
  "properties": {
    "operation": {
      "enum": [
        "copy",
        "move"
      ],
      "title": "Operation",
      "type": "string"
    },
    "source": {
      "maxLength": 500,
      "minLength": 1,
      "title": "Source",
      "type": "string"
    },
    "target": {
      "maxLength": 500,
      "minLength": 1,
      "title": "Target",
      "type": "string"
    }
  },
  "required": [
    "source",
    "target",
    "operation"
  ],
  "title": "WorkspaceTransfer",
  "type": "object"
}
```

## 管理服务

### BrowserConfig

```json
{
  "additionalProperties": false,
  "properties": {
    "enabled": {
      "title": "Enabled",
      "type": "boolean"
    },
    "executable_path": {
      "default": "",
      "maxLength": 1024,
      "title": "Executable Path",
      "type": "string"
    },
    "obs_key": {
      "default": "",
      "maxLength": 1024,
      "title": "Obs Key",
      "type": "string"
    }
  },
  "required": [
    "enabled"
  ],
  "title": "BrowserConfig",
  "type": "object"
}
```

### BrowserProbe

```json
{
  "properties": {
    "error": {
      "default": "",
      "title": "Error",
      "type": "string"
    },
    "executable_path": {
      "default": "",
      "title": "Executable Path",
      "type": "string"
    },
    "id": {
      "title": "Id",
      "type": "string"
    },
    "instance": {
      "title": "Instance",
      "type": "string"
    },
    "sha256": {
      "default": "",
      "title": "Sha256",
      "type": "string"
    },
    "status": {
      "default": "running",
      "enum": [
        "running",
        "succeeded",
        "failed"
      ],
      "title": "Status",
      "type": "string"
    },
    "version": {
      "default": "",
      "title": "Version",
      "type": "string"
    }
  },
  "required": [
    "id",
    "instance"
  ],
  "title": "BrowserProbe",
  "type": "object"
}
```

### BrowserSettings

```json
{
  "additionalProperties": false,
  "properties": {
    "allowed_directories": {
      "items": {
        "type": "string"
      },
      "title": "Allowed Directories",
      "type": "array"
    },
    "approval_key": {
      "title": "Approval Key",
      "type": "string"
    },
    "dependencies_installed": {
      "title": "Dependencies Installed",
      "type": "boolean"
    },
    "enabled": {
      "title": "Enabled",
      "type": "boolean"
    },
    "executable_path": {
      "default": "",
      "maxLength": 1024,
      "title": "Executable Path",
      "type": "string"
    },
    "filebed_configured": {
      "title": "Filebed Configured",
      "type": "boolean"
    },
    "instance": {
      "title": "Instance",
      "type": "string"
    },
    "obs_key": {
      "default": "",
      "maxLength": 1024,
      "title": "Obs Key",
      "type": "string"
    },
    "sandbox": {
      "title": "Sandbox",
      "type": "boolean"
    },
    "sha256": {
      "title": "Sha256",
      "type": "string"
    }
  },
  "required": [
    "enabled",
    "sha256",
    "instance",
    "sandbox",
    "dependencies_installed",
    "allowed_directories",
    "filebed_configured",
    "approval_key"
  ],
  "title": "BrowserSettings",
  "type": "object"
}
```

### BrowserUpdate

```json
{
  "additionalProperties": false,
  "properties": {
    "enabled": {
      "title": "Enabled",
      "type": "boolean"
    },
    "executable_path": {
      "default": "",
      "maxLength": 1024,
      "title": "Executable Path",
      "type": "string"
    },
    "expected_sha256": {
      "anyOf": [
        {
          "pattern": "^[a-f0-9]{64}$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Expected Sha256"
    },
    "obs_key": {
      "default": "",
      "maxLength": 1024,
      "title": "Obs Key",
      "type": "string"
    }
  },
  "required": [
    "enabled"
  ],
  "title": "BrowserUpdate",
  "type": "object"
}
```

### BuildInfo

```json
{
  "properties": {
    "branch": {
      "default": "unknown",
      "title": "Branch",
      "type": "string"
    },
    "build_time": {
      "anyOf": [
        {
          "format": "date-time",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Build Time"
    },
    "commit": {
      "default": "unknown",
      "title": "Commit",
      "type": "string"
    },
    "version": {
      "default": "0.1.2",
      "title": "Version",
      "type": "string"
    }
  },
  "title": "BuildInfo",
  "type": "object"
}
```

### DiagnosticCatalog

```json
{
  "properties": {
    "backend": {
      "enum": [
        "sqlite",
        "postgresql"
      ],
      "title": "Backend",
      "type": "string"
    },
    "max_rows": {
      "title": "Max Rows",
      "type": "integer"
    },
    "tables": {
      "additionalProperties": {
        "$ref": "#/components/schemas/DiagnosticTable"
      },
      "title": "Tables",
      "type": "object"
    }
  },
  "required": [
    "backend",
    "max_rows",
    "tables"
  ],
  "title": "DiagnosticCatalog",
  "type": "object"
}
```

### DiagnosticSqlIn

```json
{
  "additionalProperties": false,
  "properties": {
    "params": {
      "items": {
        "anyOf": [
          {
            "maxLength": 16384,
            "type": "string"
          },
          {
            "type": "integer"
          },
          {
            "type": "number"
          },
          {
            "type": "boolean"
          },
          {
            "type": "null"
          }
        ]
      },
      "maxItems": 100,
      "title": "Params",
      "type": "array"
    },
    "sql": {
      "maxLength": 4096,
      "minLength": 1,
      "title": "Sql",
      "type": "string"
    }
  },
  "required": [
    "sql"
  ],
  "title": "DiagnosticSqlIn",
  "type": "object"
}
```

### DiagnosticSqlOut

```json
{
  "properties": {
    "affected_rows": {
      "title": "Affected Rows",
      "type": "integer"
    },
    "operation": {
      "enum": [
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE"
      ],
      "title": "Operation",
      "type": "string"
    },
    "rows": {
      "items": {
        "additionalProperties": true,
        "type": "object"
      },
      "title": "Rows",
      "type": "array"
    },
    "table": {
      "title": "Table",
      "type": "string"
    },
    "truncated": {
      "title": "Truncated",
      "type": "boolean"
    }
  },
  "required": [
    "operation",
    "table",
    "rows",
    "affected_rows",
    "truncated"
  ],
  "title": "DiagnosticSqlOut",
  "type": "object"
}
```

### DiagnosticTable

```json
{
  "properties": {
    "columns": {
      "items": {
        "type": "string"
      },
      "title": "Columns",
      "type": "array"
    },
    "insert_columns": {
      "items": {
        "type": "string"
      },
      "title": "Insert Columns",
      "type": "array"
    },
    "update_columns": {
      "items": {
        "type": "string"
      },
      "title": "Update Columns",
      "type": "array"
    },
    "writable": {
      "title": "Writable",
      "type": "boolean"
    }
  },
  "required": [
    "columns",
    "writable",
    "insert_columns",
    "update_columns"
  ],
  "title": "DiagnosticTable",
  "type": "object"
}
```

### ErrorEvent

```json
{
  "properties": {
    "exception": {
      "anyOf": [
        {
          "pattern": "^[A-Za-z_][A-Za-z0-9_.]{0,119}$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Exception"
    },
    "frames": {
      "items": {
        "$ref": "#/components/schemas/Frame"
      },
      "maxItems": 12,
      "title": "Frames",
      "type": "array"
    },
    "instance": {
      "anyOf": [
        {
          "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Instance"
    },
    "kind": {
      "enum": [
        "http_error",
        "exception",
        "log",
        "mcp_lifespan_missing"
      ],
      "title": "Kind",
      "type": "string"
    },
    "logger": {
      "anyOf": [
        {
          "pattern": "^[A-Za-z_][A-Za-z0-9_.]{0,119}$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Logger"
    },
    "pid": {
      "minimum": 1.0,
      "title": "Pid",
      "type": "integer"
    },
    "protocol": {
      "default": "background",
      "enum": [
        "mcp",
        "a2a",
        "rest",
        "http",
        "background"
      ],
      "title": "Protocol",
      "type": "string"
    },
    "request_id": {
      "anyOf": [
        {
          "pattern": "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Request Id"
    },
    "revision": {
      "anyOf": [
        {
          "pattern": "^[a-fA-F0-9]{7,64}$",
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Revision"
    },
    "status": {
      "anyOf": [
        {
          "maximum": 599.0,
          "minimum": 500.0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Status"
    },
    "timestamp": {
      "maximum": 9999999999.0,
      "minimum": 0.0,
      "title": "Timestamp",
      "type": "integer"
    },
    "worker": {
      "pattern": "^[a-f0-9]{32}$",
      "title": "Worker",
      "type": "string"
    }
  },
  "required": [
    "timestamp",
    "worker",
    "pid",
    "kind",
    "frames"
  ],
  "title": "ErrorEvent",
  "type": "object"
}
```

### ErrorPage

```json
{
  "properties": {
    "events": {
      "items": {
        "$ref": "#/components/schemas/ErrorEvent"
      },
      "title": "Events",
      "type": "array"
    },
    "partial": {
      "default": false,
      "title": "Partial",
      "type": "boolean"
    },
    "retention_seconds": {
      "default": 7200,
      "title": "Retention Seconds",
      "type": "integer"
    }
  },
  "required": [
    "events"
  ],
  "title": "ErrorPage",
  "type": "object"
}
```

### FileEntry

```json
{
  "properties": {
    "directory": {
      "title": "Directory",
      "type": "boolean"
    },
    "modified": {
      "format": "date-time",
      "title": "Modified",
      "type": "string"
    },
    "name": {
      "title": "Name",
      "type": "string"
    },
    "size": {
      "title": "Size",
      "type": "integer"
    }
  },
  "required": [
    "name",
    "directory",
    "size",
    "modified"
  ],
  "title": "FileEntry",
  "type": "object"
}
```

### FileListing

```json
{
  "properties": {
    "cwd": {
      "title": "Cwd",
      "type": "string"
    },
    "directory": {
      "title": "Directory",
      "type": "string"
    },
    "entries": {
      "items": {
        "$ref": "#/components/schemas/FileEntry"
      },
      "title": "Entries",
      "type": "array"
    },
    "instance": {
      "title": "Instance",
      "type": "string"
    },
    "obs_import": {
      "title": "Obs Import",
      "type": "boolean"
    },
    "obs_upload": {
      "title": "Obs Upload",
      "type": "boolean"
    },
    "sevenzip_active": {
      "title": "Sevenzip Active",
      "type": "boolean"
    },
    "sevenzip_install": {
      "title": "Sevenzip Install",
      "type": "boolean"
    }
  },
  "required": [
    "instance",
    "cwd",
    "directory",
    "entries",
    "obs_import",
    "obs_upload",
    "sevenzip_install",
    "sevenzip_active"
  ],
  "title": "FileListing",
  "type": "object"
}
```

### FileOperation

```json
{
  "additionalProperties": false,
  "properties": {
    "destination": {
      "anyOf": [
        {
          "maxLength": 1024,
          "minLength": 1,
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Destination"
    },
    "instance": {
      "pattern": "^[0-9a-f]{32}$",
      "title": "Instance",
      "type": "string"
    },
    "operation": {
      "enum": [
        "cp",
        "mv",
        "mkdir"
      ],
      "title": "Operation",
      "type": "string"
    },
    "path": {
      "maxLength": 1024,
      "minLength": 1,
      "title": "Path",
      "type": "string"
    }
  },
  "required": [
    "instance",
    "operation",
    "path"
  ],
  "title": "FileOperation",
  "type": "object"
}
```

### Frame

```json
{
  "properties": {
    "function": {
      "pattern": "^[A-Za-z_][A-Za-z0-9_.]{0,119}$",
      "title": "Function",
      "type": "string"
    },
    "line": {
      "maximum": 10000000.0,
      "minimum": 1.0,
      "title": "Line",
      "type": "integer"
    },
    "module": {
      "pattern": "^[A-Za-z_][A-Za-z0-9_.]{0,119}$",
      "title": "Module",
      "type": "string"
    }
  },
  "required": [
    "module",
    "function",
    "line"
  ],
  "title": "Frame",
  "type": "object"
}
```

### HTTPValidationError

```json
{
  "properties": {
    "detail": {
      "items": {
        "$ref": "#/components/schemas/ValidationError"
      },
      "title": "Detail",
      "type": "array"
    }
  },
  "title": "HTTPValidationError",
  "type": "object"
}
```

### InstallSevenZip

```json
{
  "additionalProperties": false,
  "properties": {
    "dll": {
      "anyOf": [
        {
          "maxLength": 1024,
          "minLength": 1,
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Dll"
    },
    "instance": {
      "pattern": "^[0-9a-f]{32}$",
      "title": "Instance",
      "type": "string"
    },
    "path": {
      "maxLength": 1024,
      "minLength": 1,
      "title": "Path",
      "type": "string"
    }
  },
  "required": [
    "instance",
    "path"
  ],
  "title": "InstallSevenZip",
  "type": "object"
}
```

### ObsFileEntry

```json
{
  "properties": {
    "directory": {
      "title": "Directory",
      "type": "boolean"
    },
    "key": {
      "title": "Key",
      "type": "string"
    },
    "modified": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Modified"
    },
    "name": {
      "title": "Name",
      "type": "string"
    },
    "size": {
      "anyOf": [
        {
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Size"
    }
  },
  "required": [
    "key",
    "name",
    "directory"
  ],
  "title": "ObsFileEntry",
  "type": "object"
}
```

### ObsFileListing

```json
{
  "properties": {
    "entries": {
      "items": {
        "$ref": "#/components/schemas/ObsFileEntry"
      },
      "title": "Entries",
      "type": "array"
    },
    "folder": {
      "title": "Folder",
      "type": "string"
    },
    "next_cursor": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Next Cursor"
    }
  },
  "required": [
    "folder",
    "entries"
  ],
  "title": "ObsFileListing",
  "type": "object"
}
```

### ObsFilePreview

```json
{
  "properties": {
    "content": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Content"
    },
    "key": {
      "title": "Key",
      "type": "string"
    },
    "kind": {
      "default": "metadata",
      "enum": [
        "text",
        "image",
        "metadata"
      ],
      "title": "Kind",
      "type": "string"
    },
    "modified": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Modified"
    },
    "reason": {
      "anyOf": [
        {
          "enum": [
            "unsupported",
            "too_large",
            "invalid_content"
          ],
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Reason"
    },
    "size": {
      "title": "Size",
      "type": "integer"
    },
    "truncated": {
      "default": false,
      "title": "Truncated",
      "type": "boolean"
    }
  },
  "required": [
    "key",
    "size"
  ],
  "title": "ObsFilePreview",
  "type": "object"
}
```

### ObsImport

```json
{
  "additionalProperties": false,
  "properties": {
    "instance": {
      "pattern": "^[0-9a-f]{32}$",
      "title": "Instance",
      "type": "string"
    },
    "key": {
      "maxLength": 1024,
      "minLength": 1,
      "title": "Key",
      "type": "string"
    },
    "path": {
      "maxLength": 1024,
      "minLength": 1,
      "title": "Path",
      "type": "string"
    }
  },
  "required": [
    "instance",
    "key",
    "path"
  ],
  "title": "ObsImport",
  "type": "object"
}
```

### ObsUploadResult

```json
{
  "properties": {
    "key": {
      "title": "Key",
      "type": "string"
    },
    "sha256": {
      "title": "Sha256",
      "type": "string"
    },
    "size": {
      "title": "Size",
      "type": "integer"
    }
  },
  "required": [
    "key",
    "size",
    "sha256"
  ],
  "title": "ObsUploadResult",
  "type": "object"
}
```

### ValidationError

```json
{
  "properties": {
    "ctx": {
      "title": "Context",
      "type": "object"
    },
    "input": {
      "title": "Input"
    },
    "loc": {
      "items": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "integer"
          }
        ]
      },
      "title": "Location",
      "type": "array"
    },
    "msg": {
      "title": "Message",
      "type": "string"
    },
    "type": {
      "title": "Error Type",
      "type": "string"
    }
  },
  "required": [
    "loc",
    "msg",
    "type"
  ],
  "title": "ValidationError",
  "type": "object"
}
```

### WorkspaceCleanupPatch

```json
{
  "additionalProperties": false,
  "properties": {
    "auto_cleanup": {
      "anyOf": [
        {
          "type": "boolean"
        },
        {
          "type": "null"
        }
      ],
      "title": "Auto Cleanup"
    },
    "machine_idle_seconds": {
      "anyOf": [
        {
          "maximum": 2592000.0,
          "minimum": 60.0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Machine Idle Seconds"
    },
    "tmp_idle_seconds": {
      "anyOf": [
        {
          "maximum": 2592000.0,
          "minimum": 60.0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Tmp Idle Seconds"
    }
  },
  "title": "WorkspaceCleanupPatch",
  "type": "object"
}
```

### WorkspaceCleanupPolicy

```json
{
  "properties": {
    "auto_cleanup": {
      "title": "Auto Cleanup",
      "type": "boolean"
    },
    "machine_idle_seconds": {
      "title": "Machine Idle Seconds",
      "type": "integer"
    },
    "tmp_idle_seconds": {
      "title": "Tmp Idle Seconds",
      "type": "integer"
    }
  },
  "required": [
    "auto_cleanup",
    "machine_idle_seconds",
    "tmp_idle_seconds"
  ],
  "title": "WorkspaceCleanupPolicy",
  "type": "object"
}
```

### WorkspaceCleanupRequest

```json
{
  "additionalProperties": false,
  "properties": {
    "scope": {
      "default": "expired",
      "enum": [
        "expired",
        "idle"
      ],
      "title": "Scope",
      "type": "string"
    }
  },
  "title": "WorkspaceCleanupRequest",
  "type": "object"
}
```

### WorkspaceCleanupResult

```json
{
  "properties": {
    "cleaned": {
      "title": "Cleaned",
      "type": "integer"
    },
    "failed": {
      "title": "Failed",
      "type": "integer"
    },
    "skipped": {
      "title": "Skipped",
      "type": "integer"
    }
  },
  "required": [
    "cleaned",
    "skipped",
    "failed"
  ],
  "title": "WorkspaceCleanupResult",
  "type": "object"
}
```

### _ActiveModelIn

```json
{
  "properties": {
    "model_id": {
      "title": "Model Id",
      "type": "string"
    }
  },
  "required": [
    "model_id"
  ],
  "title": "_ActiveModelIn",
  "type": "object"
}
```

### _AgentGroupModelsPatch

```json
{
  "additionalProperties": false,
  "properties": {
    "default_model_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Default Model Id"
    },
    "default_vision_model_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Default Vision Model Id"
    },
    "group_name": {
      "maxLength": 80,
      "title": "Group Name",
      "type": "string"
    }
  },
  "required": [
    "group_name"
  ],
  "title": "_AgentGroupModelsPatch",
  "type": "object"
}
```

### _AgentIn

```json
{
  "additionalProperties": false,
  "properties": {
    "default_model_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Default Model Id"
    },
    "default_vision_model_id": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Default Vision Model Id"
    },
    "description": {
      "maxLength": 10000,
      "minLength": 1,
      "title": "Description",
      "type": "string"
    },
    "disclosed_model_ids": {
      "anyOf": [
        {
          "items": {
            "type": "string"
          },
          "type": "array"
        },
        {
          "type": "null"
        }
      ],
      "title": "Disclosed Model Ids"
    },
    "documentationUrl": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Documentationurl"
    },
    "enabled": {
      "default": true,
      "title": "Enabled",
      "type": "boolean"
    },
    "group_name": {
      "anyOf": [
        {
          "maxLength": 80,
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Group Name"
    },
    "iconUrl": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Iconurl"
    },
    "name": {
      "maxLength": 200,
      "minLength": 1,
      "title": "Name",
      "type": "string"
    },
    "provider": {
      "anyOf": [
        {
          "additionalProperties": true,
          "type": "object"
        },
        {
          "type": "null"
        }
      ],
      "title": "Provider"
    },
    "skill_names": {
      "items": {
        "type": "string"
      },
      "title": "Skill Names",
      "type": "array"
    },
    "slug": {
      "maxLength": 63,
      "minLength": 1,
      "title": "Slug",
      "type": "string"
    },
    "system_prompt": {
      "default": "",
      "maxLength": 100000,
      "title": "System Prompt",
      "type": "string"
    },
    "version": {
      "default": "0.1.2",
      "title": "Version",
      "type": "string"
    }
  },
  "required": [
    "slug",
    "name",
    "description"
  ],
  "title": "_AgentIn",
  "type": "object"
}
```

### _DefaultSkillIn

```json
{
  "properties": {
    "content": {
      "maxLength": 200000,
      "minLength": 1,
      "title": "Content",
      "type": "string"
    }
  },
  "required": [
    "content"
  ],
  "title": "_DefaultSkillIn",
  "type": "object"
}
```

### _ImportIn

```json
{
  "properties": {
    "document": {
      "additionalProperties": true,
      "title": "Document",
      "type": "object"
    }
  },
  "required": [
    "document"
  ],
  "title": "_ImportIn",
  "type": "object"
}
```

### _Login

```json
{
  "properties": {
    "password": {
      "title": "Password",
      "type": "string"
    },
    "username": {
      "title": "Username",
      "type": "string"
    }
  },
  "required": [
    "username",
    "password"
  ],
  "title": "_Login",
  "type": "object"
}
```

### _ModelIn

```json
{
  "properties": {
    "max_concurrent_requests": {
      "default": 0,
      "minimum": 0.0,
      "title": "Max Concurrent Requests",
      "type": "integer"
    },
    "name": {
      "title": "Name",
      "type": "string"
    },
    "user_enabled": {
      "default": true,
      "title": "User Enabled",
      "type": "boolean"
    },
    "vision": {
      "default": false,
      "title": "Vision",
      "type": "boolean"
    }
  },
  "required": [
    "name"
  ],
  "title": "_ModelIn",
  "type": "object"
}
```

### _ModelPatch

```json
{
  "properties": {
    "max_concurrent_requests": {
      "anyOf": [
        {
          "minimum": 0.0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Max Concurrent Requests"
    },
    "name": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Name"
    },
    "user_enabled": {
      "anyOf": [
        {
          "type": "boolean"
        },
        {
          "type": "null"
        }
      ],
      "title": "User Enabled"
    },
    "vision": {
      "anyOf": [
        {
          "type": "boolean"
        },
        {
          "type": "null"
        }
      ],
      "title": "Vision"
    }
  },
  "title": "_ModelPatch",
  "type": "object"
}
```

### _PasswordSet

```json
{
  "properties": {
    "password": {
      "title": "Password",
      "type": "string"
    }
  },
  "required": [
    "password"
  ],
  "title": "_PasswordSet",
  "type": "object"
}
```

### _ProviderIn

```json
{
  "properties": {
    "api_key": {
      "title": "Api Key",
      "type": "string"
    },
    "base_url": {
      "title": "Base Url",
      "type": "string"
    },
    "name": {
      "title": "Name",
      "type": "string"
    },
    "proxy": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Proxy"
    }
  },
  "required": [
    "name",
    "base_url",
    "api_key"
  ],
  "title": "_ProviderIn",
  "type": "object"
}
```

### _ProviderPatch

```json
{
  "properties": {
    "api_key": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Api Key"
    },
    "base_url": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Base Url"
    },
    "name": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Name"
    },
    "proxy": {
      "anyOf": [
        {
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Proxy"
    }
  },
  "title": "_ProviderPatch",
  "type": "object"
}
```

### _RoleSet

```json
{
  "properties": {
    "role": {
      "title": "Role",
      "type": "string"
    }
  },
  "required": [
    "role"
  ],
  "title": "_RoleSet",
  "type": "object"
}
```

### _RuntimeConfigIn

```json
{
  "properties": {
    "max_tool_iterations": {
      "anyOf": [
        {
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Max Tool Iterations"
    }
  },
  "title": "_RuntimeConfigIn",
  "type": "object"
}
```

### _ScriptTestIn

```json
{
  "properties": {
    "args": {
      "default": "{}",
      "title": "Args",
      "type": "string"
    },
    "timeout": {
      "default": 10,
      "title": "Timeout",
      "type": "integer"
    }
  },
  "title": "_ScriptTestIn",
  "type": "object"
}
```

### _ServiceAccessIn

```json
{
  "properties": {
    "a2a_sse_keepalive": {
      "anyOf": [
        {
          "type": "boolean"
        },
        {
          "type": "null"
        }
      ],
      "title": "A2A Sse Keepalive"
    },
    "auth_mode": {
      "anyOf": [
        {
          "enum": [
            "required",
            "anonymous"
          ],
          "type": "string"
        },
        {
          "type": "null"
        }
      ],
      "title": "Auth Mode"
    }
  },
  "title": "_ServiceAccessIn",
  "type": "object"
}
```

### _ServiceAccessView

```json
{
  "properties": {
    "a2a_sse_keepalive": {
      "title": "A2A Sse Keepalive",
      "type": "boolean"
    },
    "auth_mode": {
      "enum": [
        "required",
        "anonymous"
      ],
      "title": "Auth Mode",
      "type": "string"
    }
  },
  "required": [
    "auth_mode",
    "a2a_sse_keepalive"
  ],
  "title": "_ServiceAccessView",
  "type": "object"
}
```

### _ServiceAccountIn

```json
{
  "properties": {
    "expires_days": {
      "default": 90,
      "maximum": 3650.0,
      "minimum": 1.0,
      "title": "Expires Days",
      "type": "integer"
    },
    "max_concurrent_tasks": {
      "default": 0,
      "maximum": 2147483647.0,
      "minimum": 0.0,
      "title": "Max Concurrent Tasks",
      "type": "integer"
    },
    "name": {
      "maxLength": 80,
      "minLength": 1,
      "title": "Name",
      "type": "string"
    },
    "scopes": {
      "items": {
        "type": "string"
      },
      "title": "Scopes",
      "type": "array"
    }
  },
  "required": [
    "name"
  ],
  "title": "_ServiceAccountIn",
  "type": "object"
}
```

### _ServiceAccountPatch

```json
{
  "properties": {
    "enabled": {
      "anyOf": [
        {
          "type": "boolean"
        },
        {
          "type": "null"
        }
      ],
      "title": "Enabled"
    },
    "expires_days": {
      "default": 90,
      "maximum": 3650.0,
      "minimum": 1.0,
      "title": "Expires Days",
      "type": "integer"
    },
    "max_concurrent_tasks": {
      "anyOf": [
        {
          "maximum": 2147483647.0,
          "minimum": 0.0,
          "type": "integer"
        },
        {
          "type": "null"
        }
      ],
      "title": "Max Concurrent Tasks"
    },
    "rotate": {
      "default": false,
      "title": "Rotate",
      "type": "boolean"
    }
  },
  "title": "_ServiceAccountPatch",
  "type": "object"
}
```

### _SkillApprovalIn

```json
{
  "additionalProperties": false,
  "properties": {
    "sha256": {
      "pattern": "^[0-9a-f]{64}$",
      "title": "Sha256",
      "type": "string"
    }
  },
  "required": [
    "sha256"
  ],
  "title": "_SkillApprovalIn",
  "type": "object"
}
```

### _SkillTrustBatchIn

```json
{
  "additionalProperties": false,
  "properties": {
    "action": {
      "enum": [
        "approve",
        "revoke"
      ],
      "title": "Action",
      "type": "string"
    },
    "items": {
      "items": {
        "$ref": "#/components/schemas/_SkillTrustItem"
      },
      "maxItems": 200,
      "minItems": 1,
      "title": "Items",
      "type": "array"
    }
  },
  "required": [
    "action",
    "items"
  ],
  "title": "_SkillTrustBatchIn",
  "type": "object"
}
```

### _SkillTrustItem

```json
{
  "additionalProperties": false,
  "properties": {
    "member": {
      "maxLength": 500,
      "minLength": 1,
      "title": "Member",
      "type": "string"
    },
    "pack": {
      "maxLength": 120,
      "minLength": 1,
      "title": "Pack",
      "type": "string"
    },
    "sha256": {
      "pattern": "^[0-9a-f]{64}$",
      "title": "Sha256",
      "type": "string"
    }
  },
  "required": [
    "sha256",
    "pack",
    "member"
  ],
  "title": "_SkillTrustItem",
  "type": "object"
}
```

### _ToolDispatchIn

```json
{
  "additionalProperties": false,
  "properties": {
    "enabled": {
      "title": "Enabled",
      "type": "boolean"
    }
  },
  "required": [
    "enabled"
  ],
  "title": "_ToolDispatchIn",
  "type": "object"
}
```

### _UserCreate

```json
{
  "properties": {
    "password": {
      "title": "Password",
      "type": "string"
    },
    "role": {
      "default": "user",
      "title": "Role",
      "type": "string"
    },
    "username": {
      "title": "Username",
      "type": "string"
    }
  },
  "required": [
    "username",
    "password"
  ],
  "title": "_UserCreate",
  "type": "object"
}
```

### _UserModelAccessIn

```json
{
  "additionalProperties": false,
  "properties": {
    "allowed_model_ids": {
      "anyOf": [
        {
          "items": {
            "type": "string"
          },
          "type": "array"
        },
        {
          "type": "null"
        }
      ],
      "title": "Allowed Model Ids"
    },
    "allowed_provider_ids": {
      "anyOf": [
        {
          "items": {
            "type": "string"
          },
          "type": "array"
        },
        {
          "type": "null"
        }
      ],
      "title": "Allowed Provider Ids"
    }
  },
  "required": [
    "allowed_provider_ids",
    "allowed_model_ids"
  ],
  "title": "_UserModelAccessIn",
  "type": "object"
}
```

### _UserToolAccessIn

```json
{
  "additionalProperties": false,
  "properties": {
    "allowed_tool_names": {
      "anyOf": [
        {
          "items": {
            "type": "string"
          },
          "type": "array"
        },
        {
          "type": "null"
        }
      ],
      "title": "Allowed Tool Names"
    }
  },
  "required": [
    "allowed_tool_names"
  ],
  "title": "_UserToolAccessIn",
  "type": "object"
}
```
