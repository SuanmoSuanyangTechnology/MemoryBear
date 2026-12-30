import { forwardRef, useRef, useImperativeHandle, useState } from 'react';
import clsx from 'clsx';

import NodeLibrary from './components/NodeLibrary'
import Properties from './components/Properties';
import CanvasToolbar, { type CanvasToolbarRef } from './components/CanvasToolbar';
import PortClickHandler from './components/PortClickHandler';
import { useWorkflowGraph } from './hooks/useWorkflowGraph';
import type { WorkflowRef, FeaturesConfigForm, FeaturesConfigModalRef } from '@/views/ApplicationConfig/types'
import type { Application } from '@/views/ApplicationManagement/types'
import Chat from './components/Chat/Chat';
import type { ChatRef, AddChatVariableRef, AddEnvVariableRef } from './types'
import AddChatVariable from './components/AddChatVariable';
import FeaturesConfigModal from '@/views/ApplicationConfig/components/FeaturesConfig/FeaturesConfigModal'
import AddEnvVariable from './components/AddEnvVariable';
import Operations from './components/Operations'
import { usePermission } from '@/hooks/usePermission'

interface WorkflowProps {
  appType?: Application['type'];
}
const Workflow = forwardRef<WorkflowRef, WorkflowProps>(({ appType }, ref) => {
  const { hasAction } = usePermission();
  const canEdit = hasAction('business.application:orchestration:save_config');
  const containerRef = useRef<HTMLDivElement>(null);
  const miniMapRef = useRef<HTMLDivElement>(null);
  const addChatVariableRef = useRef<AddChatVariableRef>(null)
  const addEnvVariableRef = useRef<AddEnvVariableRef>(null)
  const canvasToolbarRef = useRef<CanvasToolbarRef>(null)

  const chatRef = useRef<ChatRef>(null)
  const [collapsed, setCollapsed] = useState(false)
  const [runOpen, setRunOpen] = useState(false)
  // 使用自定义Hook初始化工作流图
  const {
    config,
    graphRef,
    selectedNode,
    zoomLevel,
    isHandMode,
    setIsHandMode,
    onDrop,
    blankClick,
    nodeClick,
    deleteEvent,
    copyEvent,
    parseEvent,
    handleSave,
    chatVariables,
    setChatVariables,
    envVariables,
    setEnvVariables,
    handleAddNotes,
    handleSaveFeaturesConfig,
    features,
    getStartNodeVariables,
    canUndo,
    canRedo,
    undo,
    redo,
    activeMemoryConfig,
  } = useWorkflowGraph({ containerRef, miniMapRef, setRunOpen });


  const onDragOver = (event: React.DragEvent) => {
    event.preventDefault();
  };
  const handleRun = () => {
    if (!canEdit) {
      blankClick()
      setRunOpen(true)
      return
    }
    handleSave(false)
      .then(() => {
        blankClick()
        setRunOpen(true)
      }).catch(() => {})
  }
  const handleToggle = () => {
    setCollapsed(prev => !prev)
  }
  const addVariable = () => {
    addChatVariableRef.current?.handleOpen()
  }
  const addEnvVariable = () => {
    addEnvVariableRef.current?.handleOpen()
  }
  const refreshCache = () => {
    canvasToolbarRef.current?.refreshCache()
  }
  /** Clear all cells from the graph. */
  const clear = () => {
    graphRef.current?.clearCells()
  }

  // Ref used to imperatively open the config modal
  const funConfigModalRef = useRef<FeaturesConfigModalRef>(null)

  /** Open the feature config modal pre-populated with the current values */
  const handleFeaturesConfig = () => {
    blankClick()
    funConfigModalRef.current?.handleOpen(features as FeaturesConfigForm)
  }

  useImperativeHandle(ref, () => ({
    handleSave,
    handleRun,
    graphRef,
    addVariable,
    chatVariables,
    addEnvVariable,
    envVariables,
    config,
    features: features,
    handleFeaturesConfig,
    handleSaveFeaturesConfig,
    nodeClick
  }))
  return (
    <div className="rb:h-full rb:min-h-0 rb:overflow-hidden rb:relative">
      {/* 左侧节点面板 */}
      <NodeLibrary
        appType={appType}
        collapsed={collapsed}
        handleToggle={handleToggle}
      />
      
      {/* 右侧画布区域 */}
      <div 
        className={clsx(`rb:absolute rb:top-0 rb:bottom-0 rb:left-0 rb:right-0 rb:transition-all`)}
        onDrop={onDrop}
        onDragOver={onDragOver}
      >
        {/* 操作按钮 */}
        <Operations
          graphRef={graphRef}
          appType={appType}
          appId={config?.app_id}
          workflowRef={ref as React.RefObject<WorkflowRef>}
          onFeaturesConfig={handleFeaturesConfig}
          onClear={clear}
          onAddVariable={addVariable}
          onAddEnvVariable={addEnvVariable}
          onRun={handleRun}
          onSave={() => handleSave().catch(() => {})}
          canEdit={canEdit}
        />
        <div ref={containerRef} className="rb:w-full rb:h-full" />
        {/* 地图工具栏 */}
        <CanvasToolbar
          ref={canvasToolbarRef}
          selectedNode={selectedNode}
          miniMapRef={miniMapRef}
          graphRef={graphRef}
          isHandMode={isHandMode}
          setIsHandMode={setIsHandMode}
          zoomLevel={zoomLevel}
          addNotes={handleAddNotes}
          canUndo={canUndo}
          canRedo={canRedo}
          onUndo={undo}
          onRedo={redo}
          config={config}
          collapsed={collapsed}
          runOpen={runOpen}
        />
      </div>
      
      {/* 右侧属性面板 */}
      {selectedNode &&
        <Properties 
          selectedNode={selectedNode}
          graphRef={graphRef}
          blankClick={blankClick}
          deleteEvent={deleteEvent}
          copyEvent={copyEvent}
          parseEvent={parseEvent}
          config={config}
          chatVariables={chatVariables}
          envVariables={envVariables}
          appId={config?.app_id}
          handleSave={canEdit ? handleSave : () => Promise.resolve()}
          nodeClick={nodeClick}
          appType={appType}
          refreshCache={refreshCache}
          activeMemoryConfig={activeMemoryConfig}
        />
      }
      <Chat
        ref={chatRef}
        data={config}
        features={features}
        graphRef={graphRef}
        appId={config?.app_id as string}
        appType={appType}
        open={runOpen}
        onOpenChange={setRunOpen}
        handleSave={canEdit ? handleSave : () => Promise.resolve()}
        refreshCache={refreshCache}
      />
      <PortClickHandler
        graph={graphRef.current}
        nodeClick={nodeClick}
        appType={appType}
      />

      <AddChatVariable
        ref={addChatVariableRef}
        variables={chatVariables}
        onChange={setChatVariables}
      />
      <AddEnvVariable
        ref={addEnvVariableRef}
        variables={envVariables}
        onChange={setEnvVariables}
      />
      {/* Modal for editing feature settings; calls refresh on save */}
      <FeaturesConfigModal
        ref={funConfigModalRef}
        refresh={handleSaveFeaturesConfig}
        source="workflow"
        chatVariables={getStartNodeVariables().map(v => ({ name: v.name, key: `start_${v.name}`, label: v.name, type: 'variable', dataType: v.type, value:`{{${v.name}}}` })) as any}
      />
    </div>
  );
});

export default Workflow;