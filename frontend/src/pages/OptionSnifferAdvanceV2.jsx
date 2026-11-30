import React, { useState, useEffect, useCallback, useRef } from 'react';
import { fetchAllV2EndpointsReadOnly } from './optionSnifferV2/v2ApiClient';
import {
  fetchV2LiveStatus,
  fetchV2LivePositions,
  fetchV2LiveFundsPreview,
} from '../components/optionSnifferV2Live/v2LiveApiClient';
import V2WorkspaceHeader from '../components/optionSnifferV2Live/V2WorkspaceHeader';
import V2LiveArmModal from '../components/optionSnifferV2Live/V2LiveArmModal';
import V2LivePositionsPanel from '../components/optionSnifferV2Live/V2LivePositionsPanel';
import V2OverviewTab from './optionSnifferV2/V2OverviewTab';
import V2SignalsTab from './optionSnifferV2/V2SignalsTab';
import V2PositionsTab from './optionSnifferV2/V2PositionsTab';
import V2AuditTab from './optionSnifferV2/V2AuditTab';

export default function OptionSnifferAdvanceV2() {
  const [activeTab, setActiveTab] = useState('overview');
  const [endpoints, setEndpoints] = useState(null);
  const [liveStatus, setLiveStatus] = useState(null);
  const [livePositions, setLivePositions] = useState(null);
  const [fundsPreview, setFundsPreview] = useState(null);
  const [liveErrors, setLiveErrors] = useState({});
  const [loading, setLoading] = useState(true);
  const [armModalOpen, setArmModalOpen] = useState(false);
  const refreshFlightRef = useRef(null);
  const endpointsRef = useRef({});

  const refreshAll = useCallback(function refresh({ forceFunds = false } = {}) {
    const running = refreshFlightRef.current;
    if (running) {
      return forceFunds ? running.then(() => refresh({ forceFunds })) : running;
    }
    const signal = AbortSignal.timeout(8000);
    const readLive = async (label, request, setData, preserveOnError = false) => {
      try {
        setData(await request());
        setLiveErrors((prev) => ({ ...prev, [label]: null }));
      } catch (error) {
        if (!preserveOnError) setData(null);
        setLiveErrors((prev) => ({ ...prev, [label]: error?.message || 'Request failed' }));
      }
    };
    const pending = Promise.allSettled([
      fetchAllV2EndpointsReadOnly({
        previousState: endpointsRef.current,
        keys: ['overview', 'positions', 'diagnostics', 'opportunities'],
        signal,
      }).then((paperRes) => {
        endpointsRef.current = paperRes;
        setEndpoints(paperRes);
      }),
      readLive('Live status', () => fetchV2LiveStatus(false, { signal }), setLiveStatus),
      readLive('Live positions', () => fetchV2LivePositions({ signal }), setLivePositions, true),
      readLive('Broker funds', () => fetchV2LiveFundsPreview(forceFunds, { signal }), setFundsPreview),
    ]).finally(() => {
      refreshFlightRef.current = null;
      setLoading(false);
    });
    refreshFlightRef.current = pending;
    return pending;
  }, []);

  useEffect(() => {
    refreshAll();
    const timer = setInterval(() => refreshAll(), 10000);
    return () => clearInterval(timer);
  }, [refreshAll]);

  const overview = endpoints?.overview?.data || null;
  const positions = endpoints?.positions?.data || null;
  const diagnostics = endpoints?.diagnostics?.data || null;
  const opportunities = endpoints?.opportunities?.data || null;
  const refreshAfterAction = () => refreshAll({ forceFunds: true });
  const endpointWarnings = [
    ['Paper positions', endpoints?.positions],
    ['System health', endpoints?.diagnostics],
    ['Signal evaluations', endpoints?.opportunities],
  ].filter(([, entry]) => entry?.error);

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 px-4 py-5 sm:px-6">
      <div className="max-w-7xl mx-auto">
        <V2WorkspaceHeader
          activeTab={activeTab}
          onSelectTab={setActiveTab}
          overview={overview}
          endpoints={endpoints}
          liveStatus={liveStatus}
          openLiveCount={livePositions?.open_packages?.length}
          fundsPreview={fundsPreview}
          isLoading={loading}
          onRefreshAll={refreshAfterAction}
          onOpenArmModal={() => setArmModalOpen(true)}
        />

        <main>
          {(endpointWarnings.length > 0 || Object.values(liveErrors).some(Boolean) || fundsPreview?.error) && (
            <div role="status" className="mb-4 space-y-1 rounded-lg border border-amber-800 bg-amber-950/50 p-3 text-xs text-amber-200">
              {endpointWarnings.map(([label, entry]) => (
                <p key={label}>{label} · {entry.stale ? `Cached as of ${entry.asOfIst || 'previous poll'}` : 'Unavailable'} · {entry.error}</p>
              ))}
              {Object.entries(liveErrors).filter(([, error]) => error).map(([label, error]) => (
                <p key={label}>{label} · {label === 'Live positions' && livePositions ? 'Showing last successful snapshot' : 'Unavailable'} · {error}</p>
              ))}
              {fundsPreview?.error && <p>Broker funds · {fundsPreview.error}</p>}
            </div>
          )}
          {activeTab === 'overview' && (
            <V2OverviewTab
              overview={overview}
              liveStatus={liveStatus}
              fundsPreview={fundsPreview}
              isLoading={loading}
            />
          )}
          {activeTab === 'signals' && (
            <V2SignalsTab overview={overview} opportunities={opportunities} />
          )}
          {activeTab === 'positions' && (
            <V2PositionsTab
              positions={positions}
              liveSubPanel={
                <V2LivePositionsPanel
                  liveStatus={liveStatus}
                  livePositions={livePositions}
                  positionsStale={Boolean(liveErrors['Live positions'])}
                  onRefreshAll={refreshAfterAction}
                />
              }
            />
          )}
          {activeTab === 'health' && (
            <V2AuditTab overview={overview} diagnostics={diagnostics} liveStatus={liveStatus} />
          )}
        </main>

        <V2LiveArmModal
          isOpen={armModalOpen}
          onClose={() => setArmModalOpen(false)}
          overview={overview}
          liveStatus={liveStatus}
          fundsPreview={fundsPreview}
          onCompleted={refreshAfterAction}
          onRefreshStatus={refreshAfterAction}
        />
      </div>
    </div>
  );
}
