import React from 'react';
import { render, screen } from '@testing-library/react';
import '@testing-library/jest-dom';
import * as echarts from 'echarts/core';
import EChart from './EChart';

jest.mock('echarts/core', () => ({ __esModule: true, init: jest.fn(), use: jest.fn() }));
jest.mock('echarts/charts', () => ({ __esModule: true, LineChart: 'line' }));
jest.mock('echarts/components', () => ({ __esModule: true }));
jest.mock('echarts/renderers', () => ({ __esModule: true, CanvasRenderer: 'canvas' }));

describe('EChart', () => {
  const originalResizeObserver = global.ResizeObserver;
  let chart;
  let observer;

  beforeEach(() => {
    chart = { setOption: jest.fn(), resize: jest.fn(), dispose: jest.fn() };
    echarts.init.mockReset().mockReturnValue(chart);
    global.ResizeObserver = jest.fn((callback) => {
      observer = { callback, observe: jest.fn(), disconnect: jest.fn() };
      return observer;
    });
  });

  afterEach(() => {
    global.ResizeObserver = originalResizeObserver;
  });

  test('draws the option into its own container', () => {
    const option = { series: [] };
    render(<EChart option={option} height={250} label="Worldlines" data-testid="chart" />);

    const container = screen.getByRole('img', { name: 'Worldlines' });
    expect(container).toBe(screen.getByTestId('chart'));
    expect(container).toHaveStyle({ height: '250px' });
    expect(echarts.init).toHaveBeenCalledWith(container);
    expect(chart.setOption).toHaveBeenCalledWith(option, { notMerge: true });
  });

  test('replaces the option on the same chart when it changes', () => {
    const { rerender } = render(<EChart option={{ series: [1] }} />);
    rerender(<EChart option={{ series: [2] }} />);

    expect(echarts.init).toHaveBeenCalledTimes(1);
    expect(chart.setOption).toHaveBeenLastCalledWith({ series: [2] }, { notMerge: true });
  });

  test('follows the container size and cleans up', () => {
    const { unmount } = render(<EChart option={{}} data-testid="chart" />);
    expect(observer.observe).toHaveBeenCalledWith(screen.getByTestId('chart'));

    observer.callback();
    expect(chart.resize).toHaveBeenCalledTimes(1);

    unmount();
    expect(observer.disconnect).toHaveBeenCalledTimes(1);
    expect(chart.dispose).toHaveBeenCalledTimes(1);
  });
});
