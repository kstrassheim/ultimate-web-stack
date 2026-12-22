import React, { useState, useEffect, useRef, useMemo } from 'react';
import { Card, Table, Badge, Row, Col, Form, InputGroup, Button, Alert } from 'react-bootstrap';
import { useMsal } from '@azure/msal-react';
import { useAuth } from '@/auth/AuthContext';
import EChart from '@/components/EChart';
import { 
  getWorldlineStatus, 
  getWorldlineHistory, 
  getDivergenceReadings,
  worldlineSocket,
  formatDivergenceReading,
  formatWorldLineChange
} from '@/api/futureGadgetApi';
import appInsights from '@/log/appInsights';
import Loading from '@/components/Loading';
import notyfService from '@/log/notyfService';
import { downloadCsv } from '@/utils/csvExport';
import {
  divergenceReadingsToCsv,
  divergenceReadingsCsvFilename
} from '@/utils/divergenceReadingsCsv';
import { useAbortController } from '@/utils/useAbortController';
// Issue #155: ECharts writes the tooltip HTML string below straight into
// the DOM, bypassing React's auto-escaping. Escape every experiment field
// here so a stored XSS on any of the fields the backend never sanitizes
// stays as text.
import { escapeHtml } from '@/utils/htmlEscape';
import './WorldlineMonitor.css';

// Helper function to get status color
const getStatusColor = (status) => {
  const statusMap = {
    'alpha': 'danger',
    'beta': 'warning',
    'steins_gate': 'success',
    'delta': 'info',
    'gamma': 'primary',
    'omega': 'dark'
  };
  return statusMap[status] || 'secondary';
};

const WorldlineMonitor = () => {
  const { instance } = useMsal();
  // Issue #165: the experiment records behind /worldline-history are the
  // same data the /lab-experiments routes gate behind the Admin role, so
  // the backend only hands them to Admins. The UI keeps the same rule:
  // a non-admin never sees an experiment's name, creator, status,
  // description or results in the chart tooltip - even if the API ever
  // answered with them.
  const { hasRole } = useAuth();
  const canSeeExperimentDetails = hasRole('admin');
  const [worldlineStatus, setWorldlineStatus] = useState(null);
  const [worldlineHistory, setWorldlineHistory] = useState([]);
  const [readings, setReadings] = useState([]);
  const [filteredReadings, setFilteredReadings] = useState([]);
  const [filters, setFilters] = useState({
    status: '',
    recordedBy: '',
    minValue: '',
    maxValue: ''
  });
  const [loading, setLoading] = useState({
    status: false,
    history: false,
    readings: false
  });
  const [error, setError] = useState(null);
  const [connectionStatus, setConnectionStatus] = useState('disconnected');
  const historyChartRef = useRef(null);
  const [chartKey, setChartKey] = useState(0); // For forcing chart re-renders
  // Issue #113: AbortController scoped to this component's mount. The
  // helper functions accept an optional `{ signal }` arg; without one
  // they fall back to their default timeout behaviour. We pass the
  // signal down so an in-flight worldline request is cancelled when
  // the WorldlineMonitor unmounts (e.g. user navigates away from the
  // Dashboard before the slow status/history fetch settles).
  const abortController = useAbortController();

  // Fetch current worldline status
  const fetchWorldlineStatus = async () => {
    setLoading(prev => ({ ...prev, status: true }));
    setError(null);

    try {
      appInsights.trackEvent({ name: 'Worldline - Fetching current status' });
      const data = await getWorldlineStatus(instance, { signal: abortController.signal });
      setWorldlineStatus(data);
    } catch (err) {
      // A caller-driven abort (component unmounted) is the silent path.
      if (err && err.name === 'AbortError') return;
      setError(`Failed to load worldline status: ${err.message}`);
      notyfService.error(`Failed to load worldline status: ${err.message}`);
      appInsights.trackException({ error: err });
    } finally {
      setLoading(prev => ({ ...prev, status: false }));
    }
  };

  // Fetch worldline history
  const fetchWorldlineHistory = async () => {
    setLoading(prev => ({ ...prev, history: true }));

    try {
      appInsights.trackEvent({ name: 'Worldline - Fetching history' });
      const data = await getWorldlineHistory(instance, { signal: abortController.signal });
      setWorldlineHistory(data);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      notyfService.error(`Failed to load worldline history: ${err.message}`);
      appInsights.trackException({ error: err });
    } finally {
      setLoading(prev => ({ ...prev, history: false }));
    }
  };

  // Fetch divergence readings
  const fetchDivergenceReadings = async () => {
    setLoading(prev => ({ ...prev, readings: true }));

    try {
      appInsights.trackEvent({ name: 'Worldline - Fetching divergence readings' });
      const data = await getDivergenceReadings(instance, {}, { signal: abortController.signal });
      setReadings(data);
      setFilteredReadings(data);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      notyfService.error(`Failed to load divergence readings: ${err.message}`);
      appInsights.trackException({ error: err });
    } finally {
      setLoading(prev => ({ ...prev, readings: false }));
    }
  };

  // Apply filters to readings
  const applyFilters = () => {
    let filtered = [...readings];
    
    if (filters.status) {
      filtered = filtered.filter(r => r.status === filters.status);
    }
    
    if (filters.recordedBy) {
      filtered = filtered.filter(r => 
        r.recorded_by?.toLowerCase().includes(filters.recordedBy.toLowerCase())
      );
    }
    
    if (filters.minValue && !isNaN(parseFloat(filters.minValue))) {
      const min = parseFloat(filters.minValue);
      filtered = filtered.filter(r => {
        const value = parseFloat(r.reading || r.value || 0);
        return value >= min;
      });
    }
    
    if (filters.maxValue && !isNaN(parseFloat(filters.maxValue))) {
      const max = parseFloat(filters.maxValue);
      filtered = filtered.filter(r => {
        const value = parseFloat(r.reading || r.value || 0);
        return value <= max;
      });
    }
    
    setFilteredReadings(filtered);
  };

  // Handle filter changes
  const handleFilterChange = (e) => {
    const { name, value } = e.target;
    setFilters(prev => ({
      ...prev,
      [name]: value
    }));
  };

  // Reset filters
  const resetFilters = () => {
    setFilters({
      status: '',
      recordedBy: '',
      minValue: '',
      maxValue: ''
    });
    setFilteredReadings(readings);
  };

  // Export the currently visible readings (post-filter, in their
  // current on-screen order) as a CSV file. The button is disabled
  // when there is nothing to export, so the click handler can
  // assume filteredReadings is non-empty.
  const handleExportReadingsCsv = () => {
    try {
      appInsights.trackEvent({ name: 'Worldline - Exporting divergence readings CSV' });
      const csv = divergenceReadingsToCsv(filteredReadings);
      downloadCsv(divergenceReadingsCsvFilename(), csv);
      notyfService.success('Divergence readings exported');
    } catch (err) {
      notyfService.error(`Failed to export readings: ${err.message}`);
      appInsights.trackException({ error: err });
    }
  };

  // Set up WebSocket for real-time updates
  useEffect(() => {
    // Initial data fetch
    fetchWorldlineStatus();
    fetchWorldlineHistory();
    fetchDivergenceReadings();
    
    // Set up WebSocket connection
    worldlineSocket.connect(instance);
    
    // Subscribe to worldline status updates
    const unsubscribe = worldlineSocket.subscribe((message) => {
      console.log("Worldline WebSocket message received:", message);
      
      // Determine the structure of the message
      let worldlineData;
      if (message.rawData) {
        worldlineData = message.rawData;
      } else {
        worldlineData = message;
      }
      
      // Update the worldline status
      if (worldlineData.current_worldline) {
        setWorldlineStatus(worldlineData);
        
        // When worldline status changes, refresh the history data for the chart
        fetchWorldlineHistory()
          .then(() => {
            // After history is loaded, ensure readings are also loaded
            /* istanbul ignore else -- the subscribe callback is registered
               once on mount (effect deps are [instance]) and closes over
               the initial `readings` state, which is always [] when the
               closure is created, so the else arm cannot run without
               restructuring the subscription (out of scope for a
               test-only story). */
            if (!readings.length) {
              return fetchDivergenceReadings();
            }
          })
          .finally(() => {
            // Force chart to re-render with new data
            setChartKey(prevKey => prevKey + 1);
          });
        
        if (worldlineData.includes_preview) {
          notyfService.info(`Previewing worldline change from: ${worldlineData.preview_experiment?.name}`);
        } else {
          notyfService.info("Worldline status updated");
        }
      }
    });
    
    // Subscribe to connection status updates
    const unsubscribeStatus = worldlineSocket.subscribeToStatus((status) => {
      if (status) {
        setConnectionStatus(status);
      }
    });
    
    return () => {
      unsubscribe();
      unsubscribeStatus();
      worldlineSocket.disconnect();
    };
  }, [instance]);

  // Apply filters when filters change
  useEffect(() => {
    applyFilters();
  }, [filters, readings]);

  // Create the memoized chart option
  const chartOption = useMemo(() => {
    // Only compute when worldlineHistory or readings change
    if (!worldlineHistory.length) {
      return {};
    }
    
    // Extract data for chart
    const labels = worldlineHistory.map((point, index) => 
      index === 0 ? 'Base' : `Exp ${index}`
    );
    
    const worldlineValues = worldlineHistory.map(point => 
      parseFloat(point.current_worldline.toFixed(6))
    );
    
    // Helper function to get actual hex color from Bootstrap color name
    const getBootstrapColor = (status) => {
      const colorMap = {
        'alpha': '#dc3545', // danger
        'beta': '#ffc107', // warning
        'steins_gate': '#198754', // success
        'delta': '#0dcaf0', // info
        'gamma': '#0d6efd', // primary
        'omega': '#212529' // dark
      };
      return colorMap[status] || '#6c757d'; // secondary as default
    };
    
    // Horizontal lines for the known divergence readings. A reading without a
    // number has no place on the axis and would break its range.
    const divergenceLines = readings.map(reading => {
      const color = getBootstrapColor(reading.status);
      return {
        name: reading.status,
        yAxis: parseFloat(formatDivergenceReading(reading)),
        lineStyle: { color },
        label: { backgroundColor: `${color}80` } // 50% transparent using hex alpha
      };
    }).filter(line => Number.isFinite(line.yAxis));
    
    const allValues = [...worldlineValues, ...divergenceLines.map(line => line.yAxis)];
    
    // Tooltip HTML for one point of the worldline
    const formatTooltip = ([{ dataIndex }]) => {
      const currentValue = worldlineValues[dataIndex];
      
      // The first point is the base worldline with no experiment
      if (dataIndex === 0) {
        return `
          <div class="worldline-tooltip">
            <div class="tooltip-title">Base Worldline</div>
            <div class="tooltip-value">Value: ${currentValue.toFixed(6)}</div>
            <div class="tooltip-info">Starting point with no experiments</div>
          </div>
        `;
      }
      
      // The API may leave out the experiment details - and it does for
      // every caller without the Admin role (issue #165).
      const experiment = canSeeExperimentDetails
        ? worldlineHistory[dataIndex].added_experiment
        : null;
      const change = currentValue - worldlineValues[dataIndex - 1];
      const changeDisplay = (change >= 0 ? '+' : '') + change.toFixed(6);
      
      return `
        <div class="worldline-tooltip">
          <div class="tooltip-title">
            ${experiment?.name ? escapeHtml(experiment.name) : `Experiment ${dataIndex}`}
          </div>
          <div class="tooltip-value">Value: ${currentValue.toFixed(6)}</div>
          <div class="tooltip-change">Change: ${changeDisplay}</div>
          ${experiment ? `
            <div class="tooltip-divider"></div>
            <div class="tooltip-creator">By: ${escapeHtml(experiment.creator_id) || 'Unknown'}</div>
            ${experiment.status ? `<div class="tooltip-status">Status: ${escapeHtml(experiment.status)}</div>` : ''}
            ${experiment.description ? `<div class="tooltip-description">${escapeHtml(experiment.description)}</div>` : ''}
            ${experiment.results ? `<div class="tooltip-results"><strong>Results:</strong> ${escapeHtml(experiment.results)}</div>` : ''}
          ` : ''}
        </div>
      `;
    };
    
    // Readable on a light and on a dark page
    const textColor = '#7d868f';
    const gridColor = 'rgba(125, 134, 143, 0.25)';
    
    return {
      color: ['#3366ff'],
      grid: { left: 90, right: 30, top: 50, bottom: 40 },
      toolbox: {
        iconStyle: { borderColor: textColor },
        feature: {
          dataZoom: { yAxisIndex: 'none' },
          restore: {},
          saveAsImage: { name: 'worldline-chart' }
        }
      },
      // Dragging pans a zoomed chart; the wheel alone keeps scrolling the page
      dataZoom: [{
        type: 'inside',
        zoomOnMouseWheel: 'ctrl',
        moveOnMouseWheel: false
      }],
      tooltip: {
        trigger: 'axis',
        confine: true,
        formatter: formatTooltip,
        padding: 10,
        backgroundColor: 'rgba(255, 255, 255, 0.95)',
        borderColor: '#ddd',
        textStyle: { color: '#212529', fontSize: 12 }
      },
      xAxis: {
        type: 'category',
        data: labels,
        axisLabel: { color: textColor },
        axisLine: { lineStyle: { color: textColor } }
      },
      yAxis: {
        type: 'value',
        name: 'Worldline Value',
        nameLocation: 'middle',
        nameGap: 70,
        nameTextStyle: { color: textColor },
        min: Math.floor(Math.min(...allValues) * 10) / 10,
        max: Math.ceil(Math.max(...allValues) * 10) / 10,
        axisLabel: { color: textColor, formatter: (value) => value.toFixed(6) },
        splitLine: { lineStyle: { color: gridColor } }
      },
      series: [{
        name: 'Worldline',
        type: 'line',
        data: worldlineValues,
        smooth: true,
        symbol: 'circle',
        symbolSize: 12,
        lineStyle: { width: 3 },
        itemStyle: { borderColor: '#fff', borderWidth: 2 },
        label: {
          show: true,
          position: 'top',
          distance: 10,
          color: textColor,
          formatter: ({ value }) => value.toFixed(6)
        },
        labelLayout: { hideOverlap: true }, // narrow screens
        markLine: {
          silent: true,
          symbol: 'none',
          lineStyle: { type: 'dashed', width: 2, opacity: 0.9 },
          label: {
            position: 'insideStartTop',
            formatter: '{b}',
            color: '#fff',
            fontSize: 11,
            fontWeight: 'bold',
            padding: [2, 5]
          },
          data: divergenceLines
        }
      }]
    };
  }, [worldlineHistory, readings, canSeeExperimentDetails]);

  return (
    <div data-testid="worldline-monitor" className="worldline-monitor">
      <h1>
        Divergence Meter
        <div className="ms-3 d-inline-block">
          <Badge bg={connectionStatus === 'connected' ? 'success' : 'danger'} data-testid="ws-status-badge">
            {connectionStatus === 'connected' ? 'Live' : 'Offline'}
          </Badge>
        </div>
      </h1>
      
      <Loading visible={loading.status || loading.history || loading.readings} message="Processing worldline data..." />
      
      {error && (
        <Alert variant="danger" className="mb-3" data-testid="worldline-error">
          {error}
        </Alert>
      )}
      
      <Row className="mb-4">
        <Col lg={6}>
          {/* Current Worldline Status Card */}
          <Card className="mb-4 h-100" data-testid="worldline-status-card">
            <Card.Header className="d-flex justify-content-between align-items-center">
              <span>Current Worldline Status</span>
              <Button
                variant="outline-primary"
                size="sm"
                onClick={fetchWorldlineStatus}
                disabled={loading.status}
                data-testid="refresh-status-btn"
              >
                Refresh
              </Button>
            </Card.Header>
            <Card.Body>
              {worldlineStatus ? (
                <div className="text-center">
                  <div className="divergence-meter mb-3">
                    <h2 data-testid="worldline-value" className="display-4">
                      {worldlineStatus.current_worldline.toFixed(6)}
                    </h2>
                    <div className="divergence-badge">
                      {worldlineStatus.closest_reading && (
                        <Badge 
                          bg={getStatusColor(worldlineStatus.closest_reading.status)} 
                          className="fs-5 px-3 py-2"
                          data-testid="worldline-badge"
                        >
                          {worldlineStatus.closest_reading.status}
                        </Badge>
                      )}
                    </div>
                  </div>
                  
                  <div className="d-flex justify-content-around text-center my-4">
                    <div>
                      <div className="text-muted">Base</div>
                      <div className="fs-5">{worldlineStatus.base_worldline.toFixed(6)}</div>
                    </div>
                    <div>
                      <div className="text-muted">Divergence</div>
                      <div className="fs-5">{formatWorldLineChange(worldlineStatus.total_divergence)}</div>
                    </div>
                    <div>
                      <div className="text-muted">Experiments</div>
                      <div className="fs-5">{worldlineStatus.experiment_count}</div>
                    </div>
                  </div>
                  
                  {worldlineStatus.closest_reading && (
                    <div className="closest-reading mt-4 text-start">
                      <h5>Closest Known Reading:</h5>
                      <div className="px-3">
                        <div><strong>Value:</strong> {worldlineStatus.closest_reading.value.toFixed(6)}</div>
                        <div><strong>Recorded By:</strong> {worldlineStatus.closest_reading.recorded_by}</div>
                        <div><strong>Notes:</strong> {worldlineStatus.closest_reading.notes}</div>
                        <div><strong>Distance:</strong> {worldlineStatus.closest_reading.distance.toFixed(6)}</div>
                      </div>
                    </div>
                  )}
                  
                  <div className="timestamp text-muted mt-3">
                    Last updated: {new Date(worldlineStatus.timestamp).toLocaleString()}
                  </div>
                </div>
              ) : !loading.status && (
                <div className="text-center p-4" data-testid="no-worldline-status">
                  <p className="text-muted">No worldline status available.</p>
                </div>
              )}
            </Card.Body>
          </Card>
        </Col>
        
        <Col lg={6}>
          {/* Worldline History Card */}
          <Card className="mb-4 h-100" data-testid="worldline-history-card">
            <Card.Header className="d-flex justify-content-between align-items-center">
              <span>Worldline History</span>
              <Button
                variant="outline-primary"
                size="sm"
                onClick={fetchWorldlineHistory}
                disabled={loading.history}
                data-testid="refresh-history-btn"
              >
                Refresh
              </Button>
            </Card.Header>
            <Card.Body className="worldline-history">
              {!canSeeExperimentDetails && (
                <div className="small text-muted mb-3" data-testid="experiment-details-admin-only">
                  Experiment details are available to Admin users only.
                </div>
              )}
              {worldlineHistory.length > 0 ? (
                <div>
                  <div className="worldline-progression mb-4">
                    {/* Simple visualization of worldline changes */}
                    <div className="progress-container">
                      {worldlineHistory.map((point, index) => (
                        <div key={index} className="history-point" style={{ opacity: index === 0 ? 0.6 : 1 }}>
                          <div className="history-worldline">
                            <Badge 
                              bg={index === 0 ? 'secondary' : 'primary'} 
                              className="px-2 py-1 mb-1"
                            >
                              {point.current_worldline.toFixed(6)}
                            </Badge>
                          </div>
                          <div className="history-info small text-truncate">
                            {index === 0 ? 'Base' : `Experiment ${index}`}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                  
                  <div className="history-table-container">
                    <Table striped bordered hover size="sm">
                      <thead>
                        <tr>
                          <th>Step</th>
                          <th>Worldline</th>
                          <th>Change</th>
                          <th>Total Divergence</th>
                        </tr>
                      </thead>
                      <tbody>
                        {worldlineHistory.map((point, index) => (
                          <tr key={index}>
                            <td>{index === 0 ? 'Base' : `Exp ${index}`}</td>
                            <td>{point.current_worldline.toFixed(6)}</td>
                            <td>
                              {index === 0 ? 'N/A' : formatWorldLineChange(
                                point.current_worldline - worldlineHistory[index - 1].current_worldline
                              )}
                            </td>
                            <td>{formatWorldLineChange(point.total_divergence)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </Table>
                  </div>
                </div>
              ) : !loading.history && (
                <div className="text-center p-4" data-testid="no-worldline-history">
                  <p className="text-muted">No worldline history available.</p>
                </div>
              )}
            </Card.Body>
          </Card>
        </Col>
      </Row>
      
      {/* New Chart Card */}
      <Card className="mb-4" data-testid="worldline-chart-card">
        <Card.Header className="d-flex justify-content-between align-items-center">
          <span>Worldline Divergence Chart</span>
          <Button
            variant="outline-primary"
            size="sm"
            onClick={() => {
              // Start loading indicators before any async operations
              setLoading(prev => ({ ...prev, history: true, readings: true }));
              
              // Create a sequence of promises
              Promise.all([
                fetchWorldlineHistory(),
                fetchDivergenceReadings()
              ])
              .then(() => {
                // Only update chart key after both data sources are loaded
                setChartKey(prevKey => prevKey + 1);
              })
              .finally(() => {
                // Ensure loading states are cleaned up even if there's an error
                setLoading(prev => ({ ...prev, history: false, readings: false }));
              });
            }}
            disabled={loading.history || loading.readings}
            data-testid="refresh-chart-btn"
          >
            Refresh Chart
          </Button>
        </Card.Header>
        <Card.Body>
          {loading.history || loading.readings ? (
            <div className="text-center p-4" data-testid="loading-chart">
              <p className="text-muted">Loading chart data...</p>
            </div>
          ) : worldlineHistory.length > 0 && readings.length > 0 ? (
            <div className="chart-container" data-testid="worldline-chart">
              <EChart
                data-testid="worldline-echart"
                key={chartKey} // Force re-render when data changes
                option={chartOption}
                height={400}
                label="Worldline values with the known divergence lines"
              />
              <div className="chart-legend mt-3">
                <div className="small text-muted mb-2">Known Divergence Lines:</div>
                <div className="d-flex flex-wrap gap-2">
                  {readings.map(reading => (
                    <Badge 
                      key={reading.id}
                      bg={getStatusColor(reading.status)}
                      className="d-flex align-items-center p-2"
                    >
                      <div className="me-1">{reading.status}:</div>
                      <div>{formatDivergenceReading(reading)}</div>
                    </Badge>
                  ))}
                </div>
              </div>
            </div>
          ) : (
            <div className="text-center p-4" data-testid="no-chart-data">
              <p className="text-muted">No data available to generate chart.</p>
            </div>
          )}
        </Card.Body>
      </Card>

      {/* Divergence Readings Card */}
      <Card className="mb-4" data-testid="divergence-readings-card">
        <Card.Header className="d-flex justify-content-between align-items-center">
          <span>Divergence Meter Readings</span>
          <div className="d-flex gap-2">
            <Button
              variant="outline-secondary"
              size="sm"
              onClick={handleExportReadingsCsv}
              disabled={loading.readings || filteredReadings.length === 0}
              data-testid="export-readings-csv-btn"
            >
              Export CSV
            </Button>
            <Button
              variant="outline-primary"
              size="sm"
              onClick={fetchDivergenceReadings}
              disabled={loading.readings}
              data-testid="refresh-readings-btn"
            >
              Refresh
            </Button>
          </div>
        </Card.Header>
        <Card.Body>
          {/* Filters */}
          <div className="filters mb-3">
            <Row>
              <Col md={3} className="mb-2">
                <Form.Group>
                  <Form.Label>Status</Form.Label>
                  <Form.Select
                    name="status"
                    value={filters.status}
                    onChange={handleFilterChange}
                    data-testid="status-filter"
                  >
                    <option value="">All</option>
                    <option value="alpha">Alpha</option>
                    <option value="beta">Beta</option>
                    <option value="steins_gate">Steins;Gate</option>
                    <option value="delta">Delta</option>
                    <option value="gamma">Gamma</option>
                    <option value="omega">Omega</option>
                  </Form.Select>
                </Form.Group>
              </Col>
              <Col md={3} className="mb-2">
                <Form.Group>
                  <Form.Label>Recorded By</Form.Label>
                  <Form.Control
                    type="text"
                    name="recordedBy"
                    value={filters.recordedBy}
                    onChange={handleFilterChange}
                    data-testid="recorded-by-filter"
                  />
                </Form.Group>
              </Col>
              <Col md={3} className="mb-2">
                <Form.Group>
                  <Form.Label>Min Value</Form.Label>
                  <Form.Control
                    type="number"
                    step="0.000001"
                    name="minValue"
                    value={filters.minValue}
                    onChange={handleFilterChange}
                    data-testid="min-value-filter"
                  />
                </Form.Group>
              </Col>
              <Col md={3} className="mb-2">
                <Form.Group>
                  <Form.Label>Max Value</Form.Label>
                  <Form.Control
                    type="number"
                    step="0.000001"
                    name="maxValue"
                    value={filters.maxValue}
                    onChange={handleFilterChange}
                    data-testid="max-value-filter"
                  />
                </Form.Group>
              </Col>
            </Row>
            <div className="text-end">
              <Button
                variant="outline-secondary"
                size="sm"
                onClick={resetFilters}
                data-testid="reset-filters-btn"
              >
                Reset Filters
              </Button>
            </div>
          </div>
          
          {/* Readings Table */}
          {filteredReadings.length > 0 ? (
            <Table striped bordered hover responsive data-testid="readings-table">
              <thead>
                <tr>
                  <th>Reading</th>
                  <th>Status</th>
                  <th>Recorded By</th>
                  <th>Notes</th>
                </tr>
              </thead>
              <tbody>
                {filteredReadings.map(reading => (
                  <tr key={reading.id} data-testid={`reading-row-${reading.id}`}>
                    <td>{formatDivergenceReading(reading)}</td>
                    <td>
                      <Badge bg={getStatusColor(reading.status)} data-testid="reading-status-badge">
                        {reading.status}
                      </Badge>
                    </td>
                    <td>{reading.recorded_by}</td>
                    <td className="text-truncate" style={{ maxWidth: '300px' }}>{reading.notes}</td>
                  </tr>
                ))}
              </tbody>
            </Table>
          ) : !loading.readings && (
            <div className="text-center p-4" data-testid="no-readings">
              <p className="text-muted">No divergence readings found.</p>
            </div>
          )}
        </Card.Body>
      </Card>
      
      {/* Custom CSS for this component */}
      <style jsx>{`
        .divergence-meter {
          font-family: monospace;
          background-color: rgba(0, 0, 0, 0.05);
          border-radius: 8px;
          padding: 15px;
          position: relative;
        }
        
        .divergence-badge {
          margin-top: 10px;
        }
        
        .worldline-progression {
          overflow-x: auto;
          padding: 20px 0;
        }
        
        .progress-container {
          display: flex;
          align-items: center;
          min-width: 100%;
          position: relative;
          padding: 20px 0;
        }
        
        .progress-container::before {
          content: '';
          position: absolute;
          height: 2px;
          background-color: #dee2e6;
          top: 50%;
          left: 0;
          right: 0;
          z-index: 0;
        }
        
        .history-point {
          display: flex;
          flex-direction: column;
          align-items: center;
          z-index: 1;
          background-color: white;
          margin-right: 20px;
        }
        
        .history-info {
          max-width: 100px;
          text-align: center;
        }
        
        .history-table-container {
          max-height: 300px;
          overflow-y: auto;
        }
      `}</style>
    </div>
  );
};

export default WorldlineMonitor;